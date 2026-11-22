"""PPE dashboard servisi (Docker), çok kameralı. Model BURADA çalışmaz.
PC'deki dedektör her kamera için /ingest/frame ile etiketli kare + olay gönderir.
Tarayıcı tüm kareleri TEK WebSocket (/ws) üzerinden alır (tarayıcının 6 bağlantı sınırına takılmamak için)."""
import asyncio
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile, WebSocket
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError

import camconf
import camhealth
import observability as ops
from auth import routes as auth_routes
from auth import security
from auth import store as auth_store
from auth.routes import require, require_csrf
from auth.security import AuthCtx
from db import camconfigs, history, reviews
from db import repository as repo
from db.health import check_ready
from db.session import get_engine, get_session
from ingest import schemas, snapshots
from ingest.redact import redact_source, redact_text
from maintenance.retention import configured_days as _retention_days

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
INGEST_TOKEN = os.getenv("INGEST_TOKEN", "")
# Kesintisiz token rotasyonu: geçiş süresince ikinci (yeni) token da kabul edilir. Bkz. docs/SECURITY.md.
INGEST_TOKEN_NEXT = os.getenv("INGEST_TOKEN_NEXT", "")
STALE_AFTER = float(os.getenv("STALE_AFTER", 5))
MAX_ALERTS = 300
# Sınırlar. Olay payload'ı (form alanı) Starlette tarafından zaten 1 MiB ile sınırlıdır.
MAX_FRAME_BYTES = int(os.getenv("MAX_FRAME_BYTES", 2 * 1024 * 1024))
MAX_EVENTS_PER_REQUEST = int(os.getenv("MAX_EVENTS_PER_REQUEST", 200))
MAX_SNAPSHOT_BYTES = int(os.getenv("MAX_SNAPSHOT_BYTES", 1024 * 1024))
MAX_REPORT_BYTES = int(os.getenv("MAX_REPORT_BYTES", 1024 * 1024))
MAX_REPORT_ROWS = int(os.getenv("MAX_REPORT_ROWS", 5000))
MAX_EVENTS_BODY_BYTES = int(os.getenv("MAX_EVENTS_BODY_BYTES", 8 * 1024 * 1024))   # /ingest/events (outbox batch)
HEARTBEAT_SEC = float(os.getenv("HEARTBEAT_SEC", 30))     # olaysız karelerde en sık DB canlılık yazımı
WS_RECHECK_SEC = float(os.getenv("WS_RECHECK_SEC", 15))   # açık WebSocket'te oturumun yeniden doğrulanma aralığı
# FAZ 06-A kamera/supervisor sağlığı (camhealth.py). SUPERVISOR_HEALTH_FILE boş = supervisor bilgisi kapalı (yalnız
# ingest verisi kullanılır). Dosya Windows host'taki supervisor'ın dışa aktarımıdır; container'a SALT OKUNUR bağlanır.
SUPERVISOR_HEALTH_FILE = os.getenv("SUPERVISOR_HEALTH_FILE", "").strip() or None
HEALTH_INGEST_STALE_SEC = float(os.getenv("HEALTH_INGEST_STALE_SEC", 20))   # bu kadar kare gelmezse ingest bayat
HEALTH_POLL_AFTER_SEC = 10                                                 # arayüz yoklama aralığı (sunucu önerisi)
# FAZ 06-B: arka plan durum izleyicisi (geçmiş + panel içi uyarı). 0 = kapalı (testler elle besler).
HEALTH_TRACK_SEC = float(os.getenv("HEALTH_TRACK_SEC", 2))
HEALTH_ALERT_RULES = {st: (sev, float(os.getenv(f"HEALTH_ALERT_{st}_SEC", sec)))
                      for st, (sev, sec) in camhealth.DEFAULT_RULES.items()}

log = logging.getLogger("ppe.ingest")
for _w in security.validate_config(tuple(t for t in (INGEST_TOKEN, INGEST_TOKEN_NEXT) if t)):
    log.warning(_w)


def load_build_info(path: Path = Path(__file__).with_name("build-info.json")) -> dict:
    """FAZ 01 build provenance (Dockerfile / scripts/build_image.py). Dosya yoksa (kaynaktan çalıştırma, testler)
    veya bozuksa UNVERIFIED. verified=True yalnız release + temiz ağaç + bilinen commit için."""
    keys = ("revision", "branch", "created", "tree_state", "version", "kind")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        info = {k: str(raw.get(k, "unknown"))[:80] for k in keys}
    except (OSError, ValueError, AttributeError):
        info = {k: "unknown" for k in keys}
    info["verified"] = (info["kind"] == "release" and info["tree_state"] == "clean"
                        and len(info["revision"]) == 40 and all(c in "0123456789abcdef" for c in info["revision"]))
    return info


BUILD_INFO = load_build_info()
if not BUILD_INFO["verified"]:
    log.warning("UYARI: DEVELOPMENT/UNVERIFIED imaj (kind=%s, tree=%s, revision=%s) — üretim/pilot için "
                "scripts/build_image.py --release ile temiz commit'ten oluşturulmuş imaj kullanın.",
                BUILD_INFO["kind"], BUILD_INFO["tree_state"], BUILD_INFO["revision"][:12])

SNAP_DIR = DATA_DIR / "snapshots"
SNAP_DIR.mkdir(parents=True, exist_ok=True)
# FAZ 03: görüntü saklama süresi (gün; maintenance.retention ile aynı ayar). Tanımlıysa süresi dolup imha edilmiş
# görüntü "dosya bulunamadı" hatasından ayrı bildirilir. Geçersiz değer açılışı durdurur (sessizce yok sayılmaz).
SNAPSHOT_RETENTION_DAYS = _retention_days()

EMPTY_SUMMARY = {"t": 0, "people": 0, "ok": 0, "viol": 0, "analyzing": 0,
                 "raw_helmets": 0, "raw_vests": 0}


class Cam:
    def __init__(self, cid, idx, name):
        self.id, self.idx, self.name = cid, idx, name
        self.cond = threading.Condition()
        self.jpeg, self.frame_no, self.last_ingest = None, 0, 0.0
        self.last_ingest_mono = None          # FAZ 06-A: sağlık tazeliği için sunucu monotonic gözlem zamanı
        self.summary = dict(EMPTY_SUMMARY)
        self.people = []
        self.report = []
        self.meta = {"source": "-", "fps": 0, "width": 0, "height": 0, "status": "starting",
                     "error": None, "loop": 0, "proc_fps": 0.0}


LOCK = threading.Lock()          # CAMS sözlüğü + uyarılar
CAMS = {}
ALERTS, ALERT_SEQ = [], 0

# OpenAPI/Swagger kapalı: API yüzeyini anonim kullanıcıya listelemez.
app = FastAPI(title="PPE Dashboard", docs_url=None, redoc_url=None, openapi_url=None)
STATIC = Path(__file__).parent / "static"
INDEX_HTML = (STATIC / "index.html").read_bytes()     # bellekten sunulur (Range işleme yolu yok)


def _ingest_rejected(conn):
    _rlog("auth", "UYARI: geçersiz/eksik X-Token ile ingest isteği reddedildi (401). Dedektör bu olayları "
                  "DÜŞÜRÜR: detector/.env ve kök .env içindeki INGEST_TOKEN aynı olmalı.")
    security.audit("ingest_auth", "denied", conn=conn, detail={"path": conn.url.path[:120]},
                   dedupe=f"ingest:{security.client_ip(conn)}")


# Makine token'ı middleware'de gövde okunmadan denetlenir; _auth handler içinde ikinci savunma hattıdır.
app.add_middleware(security.SecurityMiddleware, csp=security.csp_for(STATIC / "index.html"),
                   ingest_tokens=lambda: (INGEST_TOKEN, INGEST_TOKEN_NEXT), on_ingest_reject=_ingest_rejected)
# FAZ 9: en dıştaki katman — güvenlik retleri (400/401) dahil tüm HTTP isteklerini route şablonuyla sayar.
app.add_middleware(ops.OpsMiddleware, static_routes=("/ingest/frame", "/ingest/events", "/ingest/report", "/healthz",
                                                     "/health/ready", "/api/state", "/ws"))
app.include_router(auth_routes.router)


def _auth(token: Optional[str], request: Optional[Request] = None):
    """Makine kimliği (dedektör). Tarayıcı oturum çerezi burada HİÇ dikkate alınmaz."""
    tokens = [t for t in (INGEST_TOKEN, INGEST_TOKEN_NEXT) if t]
    if not tokens:
        return
    given = (token or "").encode()
    if not any([hmac.compare_digest(given, t.encode()) for t in tokens]):
        if request is not None:
            _ingest_rejected(request)
        raise HTTPException(status_code=401, detail="bad token")


_LAST_LOG: dict = {}


def _rlog(key, msg, every=10.0):
    now = time.monotonic()
    if now - _LAST_LOG.get(key, -every) >= every:
        _LAST_LOG[key] = now
        log.warning(msg)


SUP_FEED = camhealth.SupervisorFeed(
    SUPERVISOR_HEALTH_FILE, stale_sec=float(os.getenv("SUPERVISOR_HEALTH_STALE_SEC", 15)),
    max_skew_sec=float(os.getenv("SUPERVISOR_HEALTH_MAX_SKEW_SEC", 300)),
    poll_sec=float(os.getenv("SUPERVISOR_HEALTH_POLL_SEC", 1)),
    on_invalid=lambda code: _rlog("suphealth", f"UYARI: supervisor sağlık dosyası reddedildi ({code}); kamera "
                                               f"sağlığı 'bilinmiyor' gösteriliyor.", 60.0))
SUP_FEED.start()                                  # yapılandırılmamışsa hiçbir şey yapmaz


def get_cam(cid: str, name: Optional[str] = None) -> Cam:
    cid = re.sub(r"[^A-Za-z0-9_-]", "_", cid or "cam1")[:40]
    with LOCK:
        cam = CAMS.get(cid)
        if cam is None:
            if len(CAMS) >= 255:
                raise HTTPException(status_code=400, detail="too many cameras")
            cam = CAMS[cid] = Cam(cid, len(CAMS), name or cid)
        if name:
            cam.name = name
    return cam


def push_alert(ev: dict, cam: Cam, snapshot_path: Optional[str] = None):
    """Yalnızca DB'ye YENİ yazılmış olay için çağrılır (commit sonrası). id = RAM sırası (DB id'si değil)."""
    global ALERT_SEQ
    with LOCK:
        ALERT_SEQ += 1
        ev["id"] = ALERT_SEQ
        ev["cam"], ev["cam_name"] = cam.id, cam.name
        ev["wall"] = time.strftime("%H:%M:%S")
        ev.pop("snapshot_b64", None)
        ev.pop("snapshot", None)                     # payload'dan gelen yola güvenilmez
        if snapshot_path:
            ev["snapshot"] = "/" + snapshot_path
        ALERTS.append(ev)
        del ALERTS[:-MAX_ALERTS]


# ---------------- dedektörden gelen veri ----------------
def _http_error(status: int, detail):
    raise HTTPException(status_code=status, detail=detail)


def _db_failure(exc: Exception):
    """DB hatasını HTTP'ye çevirir; bağlantı adresi/parola mesaja girmez."""
    if isinstance(exc, IntegrityError):
        code = getattr(exc.orig, "sqlstate", None)
        if code in ("23505", "23503"):           # benzersizlik / FK: aynı kimlikle çelişkili kayıt
            _http_error(409, "kayıt mevcut verilerle çelişiyor")
        if code == "23514":
            _http_error(422, "kayıt veritabanı kısıtlarını ihlal ediyor")
    if isinstance(exc, DBAPIError) and getattr(exc.orig, "sqlstate", None) in ("40001", "40P01"):
        _rlog("db_retry", "UYARI: eşzamanlılık çakışması (deadlock/serialization); istemci tekrar deneyecek.")
    else:
        _rlog("db_down", f"HATA: veritabanı yazımı başarısız ({type(exc).__name__}); 503 dönülüyor.")
    _http_error(503, "veritabanı şu an kullanılamıyor; tekrar deneyin")


def _safe_meta(meta: dict) -> dict:
    meta = dict(meta)
    if "health" in meta:                          # FAZ 9: dedektör sağlık/kapsam özeti — yalnız beyaz liste
        meta["health"] = ops.sanitize_health(meta["health"])
    if "outbox" in meta:
        meta["outbox"] = ops.sanitize_outbox(meta["outbox"])
    if "source" in meta:
        meta["source"] = redact_source(meta["source"])
    if meta.get("error"):
        meta["error"] = redact_text(meta["error"])[:300]
    if meta.get("source_kind") not in schemas.SOURCE_KINDS:
        meta.pop("source_kind", None)
    return meta


def _meta_run(data: schemas.FramePayload, cam_id: str) -> dict:
    """Karenin ait olduğu run'ın (yalnızca run_id geçerliyse) metadata'sı."""
    m = data.meta
    run_id = data.run_id
    if run_id is None:
        try:
            run_id = uuid.UUID(str(m.get("run_id")))
        except ValueError:
            run_id = None

    def pos_int(v):
        return v if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 1_000_000 else None

    fps = m.get("fps")
    fps = round(fps, 2) if isinstance(fps, (int, float)) and not isinstance(fps, bool) and 0 < fps < 10_000 else None
    kind = m.get("source_kind") if m.get("source_kind") in schemas.SOURCE_KINDS else None
    return {"run_id": run_id, "loop_no": pos_int(m.get("loop")), "fps": fps, "width": pos_int(m.get("width")),
            "height": pos_int(m.get("height")), "source_kind": kind, "camera_id": cam_id,
            "source_label": redact_text(data.name)[:120] if data.name and data.name.strip() else None,
            "source_ref": _source_ref(m.get("source"), kind)}


def _source_ref(source, kind) -> Optional[str]:
    """Run'a yazılacak kimlik bilgisi içermeyen kaynak referansı: dosya için yalnızca dosya adı (kullanıcı
    klasör yolu saklanmaz), URL için sunucu tarafında maskelenmiş adres."""
    if not isinstance(source, str) or not source.strip() or source == "-":
        return None
    if kind == "file" or (kind is None and "://" not in source):
        return redact_text(re.split(r"[\\/]", source.strip())[-1])[:300] or None
    return redact_source(source)[:300]


_HB: dict = {}                                    # cam_id -> (monotonic, run_id)
_HB_LOCK = threading.Lock()
_HB_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="heartbeat")
_HB_PENDING: dict = {}                            # cam_id -> Future (kamera başına en fazla bir bekleyen yazım)


def _heartbeat(cam: Cam, run: dict):
    """Olaysız karelerde seyrek (HEARTBEAT_SEC veya run değişince) kamera/run canlılığı. Yazım ARKA PLANDA
    yapılır: DB yavaş veya kapalıyken canlı kare isteği beklemez. Başarısızlık canlı akışı etkilemez (best effort);
    olay taşıyan istekler ise hâlâ yalnızca commit sonrası 2xx alır."""
    now = time.monotonic()
    with _HB_LOCK:
        last = _HB.get(cam.id)
        if last and now - last[0] < HEARTBEAT_SEC and last[1] == run["run_id"]:
            return
        pending = _HB_PENDING.get(cam.id)
        if pending is not None and not pending.done():
            return                                # önceki yazım hâlâ sürüyor (DB yavaş): yığılma yok
        _HB[cam.id] = (now, run["run_id"])
        _HB_PENDING[cam.id] = _HB_POOL.submit(_write_heartbeat, cam.id, cam.name, run)


def _write_heartbeat(cam_id: str, name: str, run: dict):
    try:
        with ops.REG.db_write_timer("heartbeat"), get_session() as s, s.begin():
            repo.heartbeat(s, camera_id=cam_id, name=name, source_kind=run["source_kind"],
                           run_id=run["run_id"], loop_no=run["loop_no"], fps=run["fps"], width=run["width"],
                           height=run["height"], source_label=run["source_label"], source_ref=run["source_ref"])
    except (SQLAlchemyError, RuntimeError, repo.Conflict) as exc:
        _rlog("hb", f"UYARI: canlılık kaydı yazılamadı ({type(exc).__name__}); canlı akış etkilenmedi.")


def flush_heartbeats(timeout: float = 10.0):
    """Bekleyen arka plan canlılık yazımlarını bekler (testler ve kapanış için)."""
    with _HB_LOCK:
        pending = list(_HB_PENDING.values())
    for f in pending:
        f.result(timeout)


def _persist_events(cam: Cam, data: schemas.FramePayload, raw_events: list, run_labels: Optional[dict] = None) -> list:
    """Olayları doğrular, snapshot'ları hazırlar, tek transaction'da yazar. Döner: [(ham_olay, snapshot_yolu)]
    yalnızca GERÇEKTEN yeni olaylar için (commit sonrası RAM'e eklenecek)."""
    if len(raw_events) > MAX_EVENTS_PER_REQUEST:
        _http_error(413, f"istek başına en fazla {MAX_EVENTS_PER_REQUEST} olay")
    events, errors = [], []
    for i, raw in enumerate(raw_events):
        try:
            events.append(schemas.validate(schemas.EventIn, raw, ("events", i)))
        except schemas.PayloadError as exc:
            errors.extend(exc.errors)
    if errors:
        _http_error(422, errors)

    # aynı istek içindeki tekrarlar: aynı içerik -> tek kayıt, farklı içerik -> 409
    uniq: dict = {}
    for ev, raw in zip(events, raw_events):
        prev = uniq.get(ev.event_id)
        if prev is None:
            uniq[ev.event_id] = (ev, raw)
        elif prev[0].identity() != ev.identity() or prev[0].snapshot_b64 != ev.snapshot_b64:
            _http_error(409, f"event_id {ev.event_id} aynı istekte farklı içerikle tekrarlandı")
    run_cams: dict = {}
    for ev, _ in uniq.values():
        if run_cams.setdefault(ev.run_id, ev.camera_id) != ev.camera_id:
            _http_error(409, f"run {ev.run_id} aynı istekte farklı kameralarla geldi")

    # snapshot: commit'ten önce doğrulanır ve yazılır (idempotent; farklı içerik -> 409)
    paths = {}
    for ev, _ in uniq.values():
        if ev.snapshot_b64 is not None:
            try:
                paths[ev.event_id] = snapshots.store(
                    SNAP_DIR, ev.event_id, snapshots.decode(ev.snapshot_b64, MAX_SNAPSHOT_BYTES))
            except snapshots.SnapshotInvalid as exc:
                _http_error(422, [{"loc": ["events", str(ev.event_id), "snapshot_b64"], "msg": str(exc),
                                   "type": "snapshot_invalid"}])
            except snapshots.SnapshotConflict:
                _http_error(409, f"event_id {ev.event_id} için farklı içerikli snapshot zaten var")

    meta_run = _meta_run(data, cam.id)
    rows = [{"event_id": ev.event_id, "incident_id": ev.incident_id, "run_id": ev.run_id, "camera_id": ev.camera_id,
             "pid": ev.pid, "event_type": ev.type, "missing_helmet": ev.missing_helmet, "missing_vest": ev.missing_vest,
             "missing_text": ev.missing, "helmet_rate": ev.helmet_rate, "vest_rate": ev.vest_rate,
             "video_time_sec": ev.video_time_sec, "occurred_at": ev.occurred_at, "box": list(ev.box),
             "snapshot_path": paths.get(ev.event_id)} for ev, _ in uniq.values()]
    try:
        with ops.REG.db_write_timer("events"), get_session() as s, s.begin():
            for cid in sorted({ev.camera_id for ev, _ in uniq.values()}):
                repo.upsert_camera(s, cid, cam.name if cid == cam.id else cid,
                                   meta_run["source_kind"] if cid == cam.id else None)
            for run_id in sorted(run_cams, key=str):
                first = min(ev.occurred_at for ev, _ in uniq.values() if ev.run_id == run_id)
                extra = ({k: meta_run[k] for k in ("loop_no", "fps", "width", "height", "source_label", "source_kind",
                                                   "source_ref")}
                         if run_id == meta_run["run_id"] and run_cams[run_id] == cam.id else {})
                if run_labels and run_labels.get(run_id) and not extra.get("source_label"):
                    extra = {**extra, "source_label": run_labels[run_id]}     # olayla dondurulmuş etiket (ilk değer kalır)
                repo.upsert_run(s, run_id, run_cams[run_id], started_at=first, **extra)
            repo.upsert_incidents(s, [{"id": ev.incident_id, "run_id": ev.run_id, "camera_id": ev.camera_id,
                                       "pid": ev.pid} for ev, _ in uniq.values()])
            inserted = repo.insert_events(s, rows, {ev.event_id: ev.identity() for ev, _ in uniq.values()})
    except repo.Conflict as exc:
        _http_error(409, str(exc))
    except (SQLAlchemyError, RuntimeError) as exc:
        _db_failure(exc)
    ops.REG.count("events_received", len(uniq))
    ops.REG.count("events_inserted", len(inserted))
    ops.REG.count("events_duplicate_ignored", len(uniq) - len(inserted))
    return [(raw, paths.get(ev.event_id)) for ev, raw in uniq.values() if ev.event_id in inserted]


@app.post("/ingest/frame")
def ingest_frame(request: Request, frame: UploadFile = File(...), payload: str = Form(...),
                 x_token: Optional[str] = Header(None)):
    _auth(x_token, request)
    jpg = frame.file.read(MAX_FRAME_BYTES + 1)
    if len(jpg) > MAX_FRAME_BYTES:
        _http_error(413, f"kare {MAX_FRAME_BYTES} bayt sınırını aşıyor")
    try:
        data = schemas.validate(schemas.FramePayload, schemas.load_json(payload, "payload"))
    except schemas.PayloadError as exc:
        _http_error(422, exc.errors)
    cam = get_cam(data.cam, redact_text(data.name) if data.name else None)
    # canlı kare DB'den bağımsız olarak her durumda güncellenir
    with cam.cond:
        cam.jpeg = jpg
        cam.frame_no += 1
        cam.last_ingest = time.time()
        cam.last_ingest_mono = time.monotonic()
        cam.meta.update(_safe_meta(data.meta))
        cam.summary = data.summary if data.summary is not None else cam.summary
        cam.people = data.people
        cam.cond.notify_all()
    ops.REG.count("frames_received")
    if data.events:
        for raw, path in _persist_events(cam, data, data.events):   # 2xx yalnızca commit sonrası
            target = cam if raw.get("camera_id") == cam.id else get_cam(raw.get("camera_id"))
            push_alert(raw, target, path)
    else:
        _heartbeat(cam, _meta_run(data, cam.id))
    return {"ok": True}


def _persist_report(rep: schemas.ReportIn):
    meta = {"unclosed_incidents": [dict(u.model_dump(mode="json")) for u in rep.unclosed_incidents],
            "unclosed_overflow": rep.unclosed_overflow, "orphan_events": rep.orphan_events,
            "error": redact_text(rep.error)[:300] if rep.error else None,
            "video_time_sec": rep.video_time_sec}
    if rep.end_reason is not None:                # yalnız varsa: eski raporların birebir tekrarı aynı kalır
        meta["end_reason"] = rep.end_reason
    rows = [{"run_id": rep.run_id, "pid": r.pid, "first_sec": schemas.tenth(r.first, "first"),
             "last_sec": schemas.tenth(r.last, "last"), "observations": r.n, "helmet_rate": r.helmet,
             "vest_rate": r.vest, "ever_violation": r.violation} for r in rep.report]
    try:
        with ops.REG.db_write_timer("report"), get_session() as s, s.begin():
            repo.upsert_camera(s, rep.camera_id, redact_text(rep.name) if rep.name else rep.camera_id, rep.source_kind)
            repo.complete_run(s, run_id=rep.run_id, camera_id=rep.camera_id, run_status=rep.run_status,
                              started_at=rep.started_at, finished_at=rep.finished_at, loop_no=rep.loop,
                              metadata=meta, rows=rows,
                              source_label=redact_text(rep.name)[:120] if rep.name and rep.name.strip() else None,
                              source_kind=rep.source_kind)
    except repo.Conflict as exc:
        _http_error(409, str(exc))
    except (SQLAlchemyError, RuntimeError) as exc:
        _db_failure(exc)
    ops.REG.count("reports_persisted")


@app.post("/ingest/report")
async def ingest_report(request: Request, x_token: Optional[str] = Header(None)):
    await run_in_threadpool(_auth, x_token, request)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REPORT_BYTES:
            _http_error(413, f"rapor {MAX_REPORT_BYTES} bayt sınırını aşıyor")
    try:
        raw = schemas.load_json(bytes(body), "body")
        if not isinstance(raw, dict):
            raise schemas.PayloadError([{"loc": ["body"], "msg": "JSON nesnesi olmalı", "type": "dict_type"}])
        if len(raw.get("report") or []) > MAX_REPORT_ROWS:
            _http_error(413, f"rapor başına en fazla {MAX_REPORT_ROWS} kişi satırı")
        rep = schemas.validate(schemas.ReportIn, raw)
    except schemas.PayloadError as exc:
        _http_error(422, exc.errors)
    await run_in_threadpool(_persist_report, rep)                    # 2xx yalnızca commit sonrası
    cam = get_cam(rep.cam or rep.camera_id, redact_text(rep.name) if rep.name else None)
    cam.report = raw["report"]
    if rep.status:
        cam.meta["status"] = rep.status
    return {"ok": True}


@app.post("/ingest/events")
async def ingest_events(request: Request, x_token: Optional[str] = Header(None)):
    """Yalnız olay (kare YOK): dedektörün kalıcı outbox'ından teslim (FAZ 7). Gövde JSON {cam, name, events}.
    /ingest/frame ile aynı doğrulama, transaction ve event_id idempotency'si; 2xx yalnız commit sonrası.
    Canlı video/WebSocket'e dokunmaz (sahte kare üretilmez)."""
    await run_in_threadpool(_auth, x_token, request)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_EVENTS_BODY_BYTES:
            _http_error(413, f"olay gövdesi {MAX_EVENTS_BODY_BYTES} bayt sınırını aşıyor")
    try:
        raw = schemas.load_json(bytes(body), "body")
        if not isinstance(raw, dict) or not isinstance(raw.get("events"), list):
            raise schemas.PayloadError([{"loc": ["body", "events"], "msg": "events listesi gerekli", "type": "list_type"}])
        data = schemas.validate(schemas.FramePayload, {"cam": raw.get("cam"), "name": raw.get("name"),
                                                       "events": raw["events"]})
    except schemas.PayloadError as exc:
        _http_error(422, exc.errors)
    if not data.events:
        return {"ok": True, "inserted": 0}
    cam = get_cam(data.cam, redact_text(data.name) if data.name else None)
    labels = {}
    for e in data.events:                      # outbox olayları kendi run etiketini taşır (FAZ 7)
        lbl, rid = e.get("source_label"), e.get("run_id")
        if isinstance(lbl, str) and lbl.strip() and rid:
            try:
                labels.setdefault(uuid.UUID(str(rid)), redact_text(lbl)[:120])
            except ValueError:
                pass
    new = await run_in_threadpool(_persist_events, cam, data, data.events, labels)   # 2xx yalnız commit sonrası
    for raw_ev, path in new:
        target = cam if raw_ev.get("camera_id") == cam.id else get_cam(raw_ev.get("camera_id"))
        push_alert(raw_ev, target, path)
    return {"ok": True, "inserted": len(new)}


# ---------------- tarayıcıya sunulanlar ----------------
@app.get("/")
def index():
    """Yalnız uygulama kabuğu (veri içermez); veriler oturumlu API'lerden gelir. Giriş ekranı bu sayfadadır."""
    return Response(INDEX_HTML, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})


SNAP_NAME = re.compile(r"^alert_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jpg$")


@app.get("/snapshots/{name}")
def snapshot(name: str, request: Request, ctx: AuthCtx = Depends(require("supervisor"))):
    """İhlal görüntüsü: supervisor+ ve kameranın kapsamda olması. Adı bilmek erişim vermez; DB'de referansı olmayan
    veya kapsam dışı dosya 404 (var/yok bilgisi sızmaz)."""
    if not SNAP_NAME.match(name):
        raise HTTPException(status_code=404, detail="bulunamadı")
    cam = _read(history.snapshot_camera, f"snapshots/{name}")
    path = SNAP_DIR / name
    if cam is None or not ctx.camera_ok(cam) or path.is_symlink() or not path.is_file():
        raise HTTPException(status_code=404, detail="bulunamadı")
    security.audit("snapshot_access", "success", conn=request, user_id=ctx.user_id,
                   detail={"snapshot": name, "camera_id": cam}, dedupe=f"snap:{ctx.token_hash}:{name}", every=3600)
    # Snapshot'lar küçüktür (MAX_SNAPSHOT_BYTES); FileResponse'un Range ayrıştırması kullanılmaz.
    return Response(path.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})


async def _ws_auth(ws: WebSocket) -> Optional[AuthCtx]:
    try:
        return await run_in_threadpool(security.authenticate, ws)
    except HTTPException:                      # DB erişilemiyor
        return None


@app.websocket("/ws")
async def ws_feed(ws: WebSocket):
    """Mesaj: 1 bayt kamera indeksi + JPEG (biçim değişmedi). FAZ 6: aynı köken (Origin) + geçerli oturum +
    supervisor; yalnız kapsamdaki kameraların kareleri gider; oturum her ~15 sn'de yeniden doğrulanır."""
    reason, ctx = None, None
    if not security.origin_ok(ws):
        reason = "bad_origin"
    else:
        ctx = await _ws_auth(ws)
        if ctx is None or not ctx.at_least("supervisor"):
            reason = "auth_required" if ctx is None else "insufficient_role"
    if reason:
        ops.REG.ws_event("rejected")
        await run_in_threadpool(security.audit, "ws_rejected", "denied", conn=ws,
                                user_id=ctx.user_id if ctx else None, detail={"reason": reason},
                                dedupe=f"ws:{reason}:{security.client_ip(ws)}")
        await ws.close(code=1008)
        return
    await ws.accept()
    ops.REG.ws_event("accepted")
    sent = {}
    recheck = time.monotonic() + WS_RECHECK_SEC
    # FAZ 9: istemcinin kapandığı ancak receive() ile öğrenilir; kare gelmeyen bir kamerada kopmuş bağlantının
    # döngüsü (ve 15 sn'lik oturum sorgusu) aksi halde süresiz sürerdi. İstemciden gelen veri yok sayılır.
    recv = asyncio.ensure_future(ws.receive())
    try:
        while True:
            if recv.done():
                if recv.cancelled() or recv.exception() is not None                         or recv.result().get("type") == "websocket.disconnect":
                    return
                recv = asyncio.ensure_future(ws.receive())
            if time.monotonic() >= recheck:
                recheck = time.monotonic() + WS_RECHECK_SEC
                if await _ws_auth(ws) is None:      # çıkış, iptal veya süre dolumu
                    await ws.close(code=1008)
                    return
            with LOCK:
                cams = [c for c in CAMS.values() if ctx.camera_ok(c.id)]
            any_sent = False
            for c in cams:
                jpg, no = c.jpeg, c.frame_no
                if jpg is not None and sent.get(c.id) != no:
                    sent[c.id] = no
                    await ws.send_bytes(bytes([c.idx]) + jpg)
                    ops.REG.ws_event("frames_sent")
                    any_sent = True
            if not any_sent:
                await asyncio.sleep(0.03)
    except Exception:            # istemci ayrıldı
        pass
    finally:
        recv.cancel()
        ops.REG.ws_event("closed")


def _stream_allowed(request: Request, cid: str) -> bool:
    """Açık MJPEG akışında oturum geçerli, rol supervisor+ ve kamera kapsamda mı doğrular."""
    try:
        ctx = security.authenticate(request)
    except HTTPException:                      # DB erişilemiyor: /ws ile aynı davranış, akış kapanır
        return False
    return ctx is not None and ctx.at_least("supervisor") and ctx.camera_ok(cid)


def _mjpeg(cam: Cam, request: Request, cid: str):
    def gen():
        last = -1
        recheck = time.monotonic() + WS_RECHECK_SEC       # /ws ile aynı aralık: iptal ve rol düşürme akışı keser
        while True:
            with cam.cond:
                cam.cond.wait_for(lambda: cam.frame_no != last, timeout=5)
                jpg, last = cam.jpeg, cam.frame_no
            if time.monotonic() >= recheck:
                recheck = time.monotonic() + WS_RECHECK_SEC
                if not _stream_allowed(request, cid):
                    return
            if jpg is None:
                continue
            yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                   + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")


@app.get("/video_feed/{cid}")
def video_feed(cid: str, request: Request, ctx: AuthCtx = Depends(require("supervisor"))):
    with LOCK:
        cam = CAMS.get(cid)
    if cam is None or not ctx.camera_ok(cid):
        raise HTTPException(status_code=404, detail="no such camera")
    return _mjpeg(cam, request, cid)


def _meta(c: Cam):
    m = dict(c.meta)
    if m["status"] == "running" and time.time() - c.last_ingest > STALE_AFTER:
        m["status"] = "waiting_for_detector"
    return m


# ---------------- FAZ 10-A.7: rol bazlı veri sunumu ----------------
# Model türevli oranlar (PPEMonitor'ün kayan penceredeki baret/yelek eşleşme yüzdesi: olay/geçmiş helmet_rate,
# vest_rate; canlı kişi ve run raporu satırında helmet, vest) yalnız ctx.model_scores (admin) ile gider. Canlı yanıtlar
# İZİN LİSTESİYLE kurulur: dedektörün ileride ekleyeceği bir alan (ör. güven skoru) kendiliğinden tarayıcıya gitmez.
# Karar alanları (durum, eksik ekipman, zaman, kimlikler) her rol için aynıdır; RAM/DB'deki özgün veri değişmez.
ALERT_KEYS = ("id", "cam", "cam_name", "wall", "type", "pid", "t", "missing", "missing_helmet", "missing_vest",
              "event_id", "run_id", "incident_id", "camera_id", "occurred_at", "box", "orphan", "snapshot")
ALERT_SCORE_KEYS = ("helmet_rate", "vest_rate")
PEOPLE_KEYS, PEOPLE_SCORE_KEYS = ("pid", "status"), ("helmet", "vest")
REPORT_KEYS, REPORT_SCORE_KEYS = ("pid", "first", "last", "n", "violation"), ("helmet", "vest")
SUMMARY_KEYS = tuple(EMPTY_SUMMARY)
# meta serbest biçimlidir (dedektör + sağlık özeti): admin dışı rolde olasılık/oran adlı her anahtar çıkarılır.
SCORE_NAME = re.compile(r"(^|_)(conf|confidence|score|scores|prob|probs|probability|probabilities|logit|logits)$"
                        r"|_rate$")
NOT_SCORES = {"low_conf"}          # kapsam nedeni SAYISI (düşük güven yüzünden değerlendirilemeyen kişi), olasılık değil


def _pick(d, keys: tuple, extra: tuple = ()) -> dict:
    return {k: d[k] for k in keys + extra if isinstance(d, dict) and k in d}


# Teknik/tanı alanları (yalnız admin, ctx.technical): takip no, video saniyesi, run kimliği, kutu koordinatı.
ALERT_TECH_KEYS = ("pid", "t", "run_id", "box")


def _alert_out(a: dict, scores: bool, technical: bool = True) -> dict:
    keys = ALERT_KEYS if technical else tuple(k for k in ALERT_KEYS if k not in ALERT_TECH_KEYS)
    return _pick(a, keys, ALERT_SCORE_KEYS if scores else ())


def _plain_meta(m: dict) -> dict:
    """Admin dışı rol: yalnız kameranın izlenebilirlik durumu (dedektör durumu, kısa hata, sağlık bayrakları).
    Kaynak adresi, çözünürlük, fps, döngü, analiz kapsamı ve olay kuyruğu teknik ayrıntıdır; gönderilmez."""
    h = m.get("health") if isinstance(m.get("health"), dict) else {}
    flags = [f for f in h.get("flags") or [] if isinstance(f, str)]
    return {"status": m.get("status"), "error": m.get("error"), "health": {"flags": flags}}


def _scrub_scores(v):
    if isinstance(v, dict):
        return {k: _scrub_scores(x) for k, x in v.items()
                if not (isinstance(k, str) and k not in NOT_SCORES and SCORE_NAME.search(k))}
    if isinstance(v, list):
        return [_scrub_scores(x) for x in v]
    return v


@app.get("/api/state")
def state(after: int = 0, ctx: AuthCtx = Depends(require("supervisor"))):
    scores, tech = ctx.model_scores, ctx.technical
    with LOCK:
        cams = sorted((c for c in CAMS.values() if ctx.camera_ok(c.id)), key=lambda c: c.idx)
        new_alerts = [_alert_out(a, scores, tech) for a in ALERTS
                      if a["id"] > after and ctx.camera_ok(a.get("cam", ""))]
        seq = ALERT_SEQ
    cameras = [{"id": c.id, "idx": c.idx, "name": c.name,
                "meta": (_meta(c) if scores else _scrub_scores(_meta(c))) if tech else _plain_meta(_meta(c)),
                "summary": _pick(c.summary, SUMMARY_KEYS),
                "people": [_pick(p, PEOPLE_KEYS, PEOPLE_SCORE_KEYS if scores else ()) for p in c.people]}
               for c in cams]
    totals = {k: sum(c.summary.get(k, 0) for c in cams) for k in ("people", "ok", "viol", "analyzing")}
    return JSONResponse({"cameras": cameras, "totals": totals,
                         "alerts": new_alerts, "last_alert_id": seq})


@app.get("/api/alerts")
def alerts(ctx: AuthCtx = Depends(require("supervisor"))):
    scores, tech = ctx.model_scores, ctx.technical
    with LOCK:
        return [_alert_out(a, scores, tech) for a in reversed(ALERTS) if ctx.camera_ok(a.get("cam", ""))]


@app.get("/api/report")
def report(ctx: AuthCtx = Depends(require("admin"))):      # kişi-iz (track) bazlı video özeti: teknik ayrıntı
    extra = REPORT_SCORE_KEYS if ctx.model_scores else ()
    with LOCK:
        cams = sorted((c for c in CAMS.values() if ctx.camera_ok(c.id)), key=lambda c: c.idx)
    return [{**_pick(r, REPORT_KEYS, extra), "cam": c.id, "cam_name": c.name} for c in cams for r in c.report]


_DB_STATUS = ops.Cached(lambda: ops.db_status(check_ready, get_engine), ttl=5.0)
_STORAGE = ops.Cached(lambda: ops.storage_status(SNAP_DIR), ttl=30.0)


@app.get("/api/ops/metrics")
def ops_metrics(ctx: AuthCtx = Depends(require("admin"))):
    """FAZ 9 işletim metrikleri (yalnız admin; JSON). Kamera başına canlı durum + dedektör sağlık/kapsam özeti +
    outbox, HTTP/ingest/DB/WebSocket sayaçları, PostgreSQL ve snapshot deposu. Gizli bilgi/görüntü içermez."""
    if not ops.ENABLED:
        raise HTTPException(status_code=404, detail="metrikler kapalı (OPS_METRICS=0)")
    now = time.time()
    with LOCK:
        cams = sorted(CAMS.values(), key=lambda c: c.idx)
    cameras = []
    for c in cams:
        m = _meta(c)
        cameras.append({"id": c.id, "status": m.get("status"),
                        "last_frame_age_sec": round(now - c.last_ingest, 1) if c.last_ingest else None,
                        "frames_received": c.frame_no, "proc_fps": m.get("proc_fps"), "source_fps": m.get("fps"),
                        "width": m.get("width"), "height": m.get("height"),
                        "people": c.summary.get("people"), "analyzing": c.summary.get("analyzing"),
                        "health": m.get("health"), "outbox": m.get("outbox")})
    v = SUP_FEED.view()
    return {"generated_at": _iso(datetime.now(timezone.utc)), "build": BUILD_INFO, **ops.REG.snapshot(),
            "cameras": cameras,
            "supervisor_health": {"freshness": v["freshness"], "age_sec": v["age_sec"], "confirmed": v["confirmed"],
                                  "invalid_reason": v["invalid_reason"], "clock_skew_sec": v["skew_sec"],
                                  "feed": v["stats"], "tracker": HEALTH_TRACKER.stats_view()},
            "postgres": _DB_STATUS.get(), "snapshot_storage": _STORAGE.get(),
            "notes": ["sayaçlar dashboard süreci yeniden başlayınca sıfırlanır",
                      "track sayısı benzersiz kişi sayısı değildir; ANALIZ uygun sayılmaz"]}


# ---------------- FAZ 06-A: kamera ve süreç gözetimi sağlığı (salt okuma) ----------------
# Telemetri DB'ye YAZILMAZ ve olay/incident tablolarıyla karışmaz; yalnız bellekteki son durum + cameras tablosundan
# kimlik/ad (önbellekli). Uzaktan yeniden başlatma/kontrol ucu YOKTUR. Yanıtta PID, dosya yolu, kaynak adresi, hata
# metni veya token bulunmaz; teknik ayrıntı (oturum kimlikleri, ham kodlar, teslim kuyruğu) yalnız admin'e gider.
def _inventory():
    try:
        with get_session() as s:
            return history.camera_inventory(s)
    except (SQLAlchemyError, RuntimeError) as exc:
        _rlog("inventory", f"UYARI: kamera listesi okunamadı ({type(exc).__name__}); sağlık ekranı canlı veriyle sürüyor.")
        return None


_INVENTORY = ops.Cached(_inventory, ttl=30.0)


def _live_entries(view: dict, camera_ok, entries: dict) -> dict:
    """Canlı ingest ∪ supervisor dışa aktarımındaki kimlikler (DB'siz)."""
    with LOCK:
        cams = list(CAMS.values())
    for c in cams:
        if not camera_ok(c.id):
            continue
        with c.cond:
            m = dict(c.meta)
            mono = c.last_ingest_mono
        e = entries.setdefault(c.id, {"camera_id": c.id, "name": c.name, "last_seen_at": None, "ingest": None})
        e["name"] = c.name
        e["ingest"] = {"mono": mono, "status": m.get("status"), "health": m.get("health"), "outbox": m.get("outbox"),
                       "proc_fps": m.get("proc_fps")}
        rv = m.get("config_version")                          # FAZ 06-C: dedektörün UYGULADIĞI yapılandırma sürümü
        e["reported_version"] = rv if isinstance(rv, int) and not isinstance(rv, bool) and 0 < rv < 2**31 else None
    for cid in view["camera_ids"]:
        if camera_ok(cid):
            entries.setdefault(cid, {"camera_id": cid, "name": cid, "last_seen_at": None, "ingest": None})
    return entries


def _overlay_management(entries: dict, inv) -> dict:
    """FAZ 06-C: yönetilen kameranın görünen adı, saha/bölümü ve istenen pasif durumu (envanterden, önbellekli)."""
    for row in inv or []:
        e = entries.get(row["id"])
        if e is not None and row.get("managed"):
            e.update(name=row["display_name"] or e["name"], site=row["site"], managed=True,
                     disabled=not row["desired_enabled"])
    return entries


def _health_entries(ctx: AuthCtx, view: dict) -> tuple:
    """Kapsamdaki kameralar: cameras tablosu ∪ canlı ingest ∪ supervisor dışa aktarımındaki kimlikler."""
    inv = _INVENTORY.get()
    entries: dict = {}
    for row in inv or []:
        if ctx.camera_ok(row["id"]):
            entries[row["id"]] = {"camera_id": row["id"], "name": row["name"], "last_seen_at": _iso(row["last_seen_at"]),
                                  "ingest": None}
    entries = _overlay_management(_live_entries(view, ctx.camera_ok, entries), inv)
    return list(entries.values()), inv is not None


def _health_report(ctx: AuthCtx) -> dict:
    view = SUP_FEED.view()
    entries, inv_ok = _health_entries(ctx, view)
    out = camhealth.build(view, entries, now=time.monotonic(), now_wall=time.time(), technical=ctx.technical,
                          ingest_stale_sec=HEALTH_INGEST_STALE_SEC)
    tracker = HEALTH_TRACKER
    for c in out["cameras"]:                                   # FAZ 06-B: açık uyarı (kamera kartında gösterilir)
        c["alert"] = tracker.open_alert(c["camera_id"])
    out["supervisor"]["alert"] = tracker.open_alert(camhealth.SUPERVISOR)
    out["alerts"] = tracker.alerts_view(ctx.camera_ok, time.time())["counts"]
    out["inventory"] = "ok" if inv_ok else "unavailable"
    out["poll_after_sec"] = HEALTH_POLL_AFTER_SEC
    return out


# ---------------- FAZ 06-B: arka plan durum izleyicisi ----------------
# Kullanıcı isteğinden BAĞIMSIZ, kapsamsız (tüm kameralar) değerlendirir: geçiş zamanları kimse ekranı açmasa da
# doğru kaydedilir. DB'ye dokunmaz (envanter kameraları veri yoksa zaten uyarı üretmez). Hata izleyiciyi durdurmaz.
HEALTH_TRACKER = camhealth.HealthTracker(HEALTH_ALERT_RULES)


def _track_once(tracker=None, feed=None) -> None:
    tracker, feed = tracker or HEALTH_TRACKER, feed or SUP_FEED
    view = feed.view()
    now, now_wall = time.monotonic(), time.time()
    # FAZ 06-C: pasif kamera bilgisi önbellekli envanterden (en çok 30 sn'de bir tek sorgu; DB yoksa bilgi yok)
    rows = list(_overlay_management(_live_entries(view, lambda cid: True, {}), _INVENTORY.get()).values())
    rep = camhealth.build(view, rows, now=now, now_wall=now_wall, technical=True,
                          ingest_stale_sec=HEALTH_INGEST_STALE_SEC)
    tracker.observe(rep, now, now_wall)


def _track_loop(stop: threading.Event, interval: float) -> None:
    while not stop.wait(interval):
        try:
            _track_once()
        except Exception as exc:                                  # noqa: BLE001 — izleyici ölmesin
            _rlog("tracker", f"UYARI: sağlık izleyicisi turu başarısız ({type(exc).__name__}).", 60.0)


_TRACK_STOP = threading.Event()
if HEALTH_TRACK_SEC > 0:
    threading.Thread(target=_track_loop, args=(_TRACK_STOP, HEALTH_TRACK_SEC), name="health-tracker",
                     daemon=True).start()


@app.get("/api/health/cameras")
def health_cameras(ctx: AuthCtx = Depends(require("viewer"))):
    """Yetkili kameraların sağlık durumu (HEALTHY/DEGRADED/DISCONNECTED/RESTARTING/FATAL/UNKNOWN) + süreç gözetimi."""
    return JSONResponse(_health_report(ctx))


@app.get("/api/health/cameras/{camera_id}")
def health_camera(camera_id: str, ctx: AuthCtx = Depends(require("viewer"))):
    """Tek kamera. Kapsam dışı veya bilinmeyen kamera aynı 404 (var/yok bilgisi sızmaz)."""
    if not camhealth.CAMERA_ID.match(camera_id) or not ctx.camera_ok(camera_id):
        raise HTTPException(status_code=404, detail="bulunamadı")
    rep = _health_report(ctx)
    cam = next((c for c in rep["cameras"] if c["camera_id"] == camera_id), None)
    if cam is None:
        raise HTTPException(status_code=404, detail="bulunamadı")
    return JSONResponse({"generated_at": rep["generated_at"], "supervisor": rep["supervisor"], "camera": cam,
                         "poll_after_sec": rep["poll_after_sec"]})


@app.get("/api/health/cameras/{camera_id}/history")
def health_camera_history(camera_id: str, ctx: AuthCtx = Depends(require("viewer"))):
    """FAZ 06-B: kameranın son durum geçişleri (en yeni üstte; dashboard başlangıcından beri, sınırlı)."""
    if not camhealth.CAMERA_ID.match(camera_id) or not ctx.camera_ok(camera_id):
        raise HTTPException(status_code=404, detail="bulunamadı")
    if not any(c["camera_id"] == camera_id for c in _health_report(ctx)["cameras"]):
        raise HTTPException(status_code=404, detail="bulunamadı")
    return JSONResponse({"camera_id": camera_id, "tracking_since": _iso(datetime.fromtimestamp(
        HEALTH_TRACKER.started_wall, timezone.utc)), "history": HEALTH_TRACKER.history(camera_id)})


@app.get("/api/health/alerts")
def health_alerts(ctx: AuthCtx = Depends(require("viewer"))):
    """FAZ 06-B panel içi uyarılar: açık uyarılar + son 24 saatte çözülenler (kapsamdaki kameralar + süreç gözetimi).
    DB'siz ve hafif: arayüz her ekranda 30 sn'de bir yoklar (sekme rozeti). 'Gördüm' yalnız tarayıcıda tutulur."""
    out = HEALTH_TRACKER.alerts_view(ctx.camera_ok, time.time())
    out["generated_at"] = _iso(datetime.now(timezone.utc))
    out["tracking"] = HEALTH_TRACK_SEC > 0
    out["poll_after_sec"] = 30
    return JSONResponse(out)


# ---------------- FAZ 06-C: kamera yönetimi (istenen yapılandırma; kimlik bilgisi YOK) ----------------
# Kayıtlı yapılandırma dedektöre otomatik UYGULANMAZ (canlı yeniden yükleme yok, uzaktan yeniden başlatma ucu yok):
# dedektör bilgisayarında `camconfig.py sync` + dedektörün yeniden başlatılması gerekir (docs/DEPLOYMENT.md). Durum
# PENDING / APPLIED / FAILED, dedektörün bildirdiği sürümden türetilir (camconf.config_state). Silme ucu yoktur.
CAM_POLICY = camconf.Policy.from_env(os.environ)        # CAMERA_ALLOWED_NETWORKS boş -> bağlantı testi kapalı
CAM_LIMITER = camconf.Limiter()
CAM_REPORT_MAX_BYTES = 64 * 1024
CAM_SYNC_REASON = re.compile(r"^[a-z0-9_]{1,40}$")


class CameraCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    camera_id: str
    name: str
    site: Optional[str] = None
    scheme: str = "rtsp"
    host: str
    port: Optional[int] = None
    path: str = "/"
    credential_required: bool = True
    enabled: bool = True


class CameraUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    name: Optional[str] = None
    site: Optional[str] = None
    clear_site: bool = False
    scheme: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    path: Optional[str] = None
    credential_required: Optional[bool] = None


class CameraStateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)


class CameraTestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    camera_id: Optional[str] = None
    scheme: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    path: Optional[str] = None


def _invalid(exc: camconf.Invalid):
    """Doğrulama hatası: alan + Türkçe mesaj; kullanıcı girdisi (olası parola) yanıta GERİ YAZILMAZ."""
    _http_error(422, [{"loc": ["body", exc.field], "msg": exc.message, "type": "value_error"}])


def _cam_write(fn, *args):
    try:
        with get_session() as s, s.begin():
            return fn(s, *args)
    except camconfigs.Duplicate as exc:
        _http_error(409, "Bu kamera zaten yönetiliyor." if exc.kind == "managed" else
                    "Aynı kaynak (adres, port, yol) başka bir kamerada tanımlı: yinelenen kamera.")
    except camconfigs.Conflict as exc:
        raise HTTPException(status_code=409, detail={"message": "Kamera başka bir yönetici tarafından değiştirildi; "
                                                                "güncel hâli yükleyip yeniden deneyin.",
                                                     "current_revision": exc.current_revision}) from None
    except LookupError:
        _http_error(404, "bulunamadı")
    except (SQLAlchemyError, RuntimeError) as exc:
        _db_failure(exc)
    finally:
        _INVENTORY.at = -1e9                                    # sağlık/izleyici yeni adı ve pasif bilgisini görsün


def _cam_items(ctx: AuthCtx) -> list:
    view = SUP_FEED.view()
    entries, _ = _health_entries(ctx, view)
    by_entry = {e["camera_id"]: e for e in entries}
    rep = camhealth.build(view, entries, now=time.monotonic(), now_wall=time.time(), technical=False,
                          ingest_stale_sec=HEALTH_INGEST_STALE_SEC)
    configs = {k: v for k, v in _read(camconfigs.all_configs).items() if ctx.camera_ok(k)}
    admin, now = ctx.at_least("admin"), time.monotonic()
    out = []
    for h in rep["cameras"]:
        cid, cfg = h["camera_id"], configs.get(h["camera_id"])
        e = by_entry.get(cid) or {}
        ing = e.get("ingest") or {}
        fresh = ing.get("mono") is not None and now - ing["mono"] <= HEALTH_INGEST_STALE_SEC
        st = camconf.config_state(cfg, {"reported_version": e.get("reported_version"), "fresh": fresh,
                                        "health_state": h["state"], "health_reason": h["reason"]})
        item = {"camera_id": cid, "name": h["name"], "site": cfg["site"] if cfg else None, "managed": cfg is not None,
                "desired_enabled": cfg["desired_enabled"] if cfg else True, "config": st,
                "health": {"state": h["state"], "reason": h["reason"], "freshness": h["freshness"]},
                "config_updated_at": _iso(cfg["updated_at"]) if cfg else None,
                "last_test": {"at": _iso(cfg["test_at"]), "result": cfg["test_result"]}
                if cfg and cfg["test_at"] else None}
        if admin and cfg:
            item.update(source={"scheme": cfg["source_scheme"], "host": cfg["source_host"],
                                "port": cfg["source_port"], "path": cfg["source_path"]},
                        credential_required=cfg["credential_required"], config_version=cfg["config_version"],
                        revision=cfg["revision"], reported_version=e.get("reported_version"),
                        sync={"version": cfg["sync_version"], "result": cfg["sync_result"],
                              "reason": cfg["sync_reason"], "at": _iso(cfg["sync_at"])})
        out.append(item)
    return out


@app.get("/api/cameras")
def cameras_list(ctx: AuthCtx = Depends(require("viewer"))):
    """Yetkili kameraların envanteri: ad, saha, yönetim/etkinlik isteği, yapılandırma uygulama durumu, gerçek sağlık.
    Kaynak adresi ve sürüm ayrıntısı yalnız admin'e; kimlik bilgisi hiçbir role (sistemde yoktur)."""
    return JSONResponse({"cameras": _cam_items(ctx), "can_manage": ctx.at_least("admin"),
                         "connection_test": "enabled" if CAM_POLICY.configured else "not_configured",
                         "generated_at": _iso(datetime.now(timezone.utc))})


@app.get("/api/cameras/{camera_id}")
def camera_detail(camera_id: str, ctx: AuthCtx = Depends(require("viewer"))):
    if not camhealth.CAMERA_ID.match(camera_id) or not ctx.camera_ok(camera_id):
        raise HTTPException(status_code=404, detail="bulunamadı")
    item = next((c for c in _cam_items(ctx) if c["camera_id"] == camera_id), None)
    if item is None:
        raise HTTPException(status_code=404, detail="bulunamadı")
    return JSONResponse(item)


def _audit_cam(request, ctx, event, cid, reason, changes=None, version=None):
    security.audit(event, "success", conn=request, user_id=ctx.user_id,
                   detail={"camera_id": cid, "reason": reason, "changes": changes, "version": version})


@app.post("/api/cameras", status_code=201)
def camera_create(body: CameraCreateIn, request: Request, ctx: AuthCtx = Depends(require_csrf("admin"))):
    """Yeni kamera veya .env ile tanımlı mevcut kamerayı aynı kimlikle yönetime alma (geçmiş kayıtlar korunur)."""
    try:
        cid = camconf.camera_id(body.camera_id)
        src = camconf.source(body.scheme, body.host, body.port, body.path)
        fields = {"display_name": camconf.display_name(body.name), "site": camconf.site(body.site),
                  "source_scheme": src["scheme"], "source_host": src["host"], "source_port": src["port"],
                  "source_path": src["path"], "credential_required": body.credential_required,
                  "desired_enabled": body.enabled}
    except camconf.Invalid as exc:
        _invalid(exc)
    if not ctx.camera_ok(cid):
        security.deny(request, 403, "camera_scope", ctx, required="admin")
    row = _cam_write(camconfigs.create, cid, fields, ctx.user_id)
    _audit_cam(request, ctx, "camera_config", cid, "create", sorted(fields), row["config_version"])
    return JSONResponse(next(c for c in _cam_items(ctx) if c["camera_id"] == cid), status_code=201)


def _managed_or_404(ctx: AuthCtx, camera_id: str) -> dict:
    if not camhealth.CAMERA_ID.match(camera_id) or not ctx.camera_ok(camera_id):
        raise HTTPException(status_code=404, detail="bulunamadı")
    cfg = _read(camconfigs.get, camera_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="bulunamadı")
    return cfg


@app.patch("/api/cameras/{camera_id}")
def camera_update(camera_id: str, body: CameraUpdateIn, request: Request,
                  ctx: AuthCtx = Depends(require_csrf("admin"))):
    cfg = _managed_or_404(ctx, camera_id)
    try:
        changes = {}
        if body.name is not None:
            changes["display_name"] = camconf.display_name(body.name)
        if body.clear_site:
            changes["site"] = None
        elif body.site is not None:
            changes["site"] = camconf.site(body.site)
        if any(v is not None for v in (body.scheme, body.host, body.port, body.path)):
            scheme = body.scheme if body.scheme is not None else cfg["source_scheme"]
            src = camconf.source(scheme, body.host if body.host is not None else cfg["source_host"],
                                 body.port if body.port is not None else
                                 (cfg["source_port"] if scheme == cfg["source_scheme"] else None),
                                 body.path if body.path is not None else cfg["source_path"])
            changes.update(source_scheme=src["scheme"], source_host=src["host"], source_port=src["port"],
                           source_path=src["path"])
        if body.credential_required is not None:
            changes["credential_required"] = body.credential_required
    except camconf.Invalid as exc:
        _invalid(exc)
    row, changed = _cam_write(camconfigs.update_config, camera_id, body.expected_revision, changes, ctx.user_id)
    if changed:
        _audit_cam(request, ctx, "camera_config", camera_id, "update", sorted(changed), row["config_version"])
    return JSONResponse(next(c for c in _cam_items(ctx) if c["camera_id"] == camera_id))


def _set_enabled(camera_id: str, body: CameraStateIn, request: Request, ctx: AuthCtx, enabled: bool):
    _managed_or_404(ctx, camera_id)
    row, changed = _cam_write(camconfigs.update_config, camera_id, body.expected_revision,
                              {"desired_enabled": enabled}, ctx.user_id)
    if changed:
        _audit_cam(request, ctx, "camera_config", camera_id, "enable" if enabled else "disable",
                   ["desired_enabled"], row["config_version"])
    return JSONResponse(next(c for c in _cam_items(ctx) if c["camera_id"] == camera_id))


@app.post("/api/cameras/{camera_id}/enable")
def camera_enable(camera_id: str, body: CameraStateIn, request: Request,
                  ctx: AuthCtx = Depends(require_csrf("admin"))):
    return _set_enabled(camera_id, body, request, ctx, True)


@app.post("/api/cameras/{camera_id}/disable")
def camera_disable(camera_id: str, body: CameraStateIn, request: Request,
                   ctx: AuthCtx = Depends(require_csrf("admin"))):
    """Pasifleştirme İSTEĞİ: geçmiş olaylar, snapshot'lar, bekleyen outbox ve kamera yetkileri DEĞİŞMEZ."""
    return _set_enabled(camera_id, body, request, ctx, False)


@app.post("/api/cameras/test")
def camera_test(body: CameraTestIn, request: Request, ctx: AuthCtx = Depends(require_csrf("admin"))):
    """Kimlik bilgisiz RTSP bağlantı testi (dashboard container ağından; SSRF korumalı, sınırlı). Kayıtlı kamera
    (camera_id) veya kaydedilmemiş form değerleri sınanabilir. Başarı yalnız 'RTSP sunucusu bu adresten yanıt verdi'
    demektir; görüntü akışı ve parola doğrulanmaz."""
    cid = None
    try:
        if body.camera_id is not None:
            cfg = _managed_or_404(ctx, body.camera_id)
            cid = body.camera_id
            src = {"scheme": cfg["source_scheme"], "host": cfg["source_host"], "port": cfg["source_port"],
                   "path": cfg["source_path"]}
        else:
            src = camconf.source(body.scheme or "rtsp", body.host, body.port, body.path)
    except camconf.Invalid as exc:
        _invalid(exc)
    if not CAM_LIMITER.acquire(ctx.user_id):
        raise HTTPException(status_code=429, detail="Çok sık bağlantı testi; bir dakika sonra yeniden deneyin.")
    try:
        res = camconf.probe(src, CAM_POLICY)
    finally:
        CAM_LIMITER.release()
    if cid is not None:
        try:
            with get_session() as s, s.begin():
                camconfigs.record_test(s, cid, res["result"])
        except (SQLAlchemyError, RuntimeError):
            pass
    security.audit("camera_test", "success", conn=request, user_id=ctx.user_id,
                   detail={"camera_id": cid, "reason": res["result"]})
    return JSONResponse({**res, "camera_id": cid})


# Dedektör bilgisayarı (camconfig.py) için makine uçları: INGEST_TOKEN (middleware gövdeden ÖNCE denetler + _auth).
def _require_token_configured():
    if not any((INGEST_TOKEN, INGEST_TOKEN_NEXT)):
        _http_error(403, "INGEST_TOKEN yapılandırılmamış: kamera yapılandırması kimliksiz paylaşılmaz")


@app.get("/ingest/cameras/config")
def ingest_camera_config(request: Request, x_token: Optional[str] = Header(None)):
    """İstenen yapılandırma (yalnız yönetilen kameralar; kimlik bilgisi YOK — sistemde bulunmaz)."""
    _auth(x_token, request)
    _require_token_configured()
    rows = _read(camconfigs.all_configs)
    return {"schema": "ppe.camera-config/1", "generated_at": _iso(datetime.now(timezone.utc)), "cameras": [
        {"camera_id": r["camera_id"], "name": r["display_name"], "scheme": r["source_scheme"], "host": r["source_host"],
         "port": r["source_port"], "path": r["source_path"], "enabled": r["desired_enabled"],
         "credential_required": r["credential_required"], "config_version": r["config_version"]}
        for _, r in sorted(rows.items())]}


@app.post("/ingest/cameras/report")
async def ingest_camera_report(request: Request, x_token: Optional[str] = Header(None)):
    """`camconfig.py sync` sonucu (staged / failed). Sıkı doğrulama; bilinmeyen kamera ve eski/gelecek sürüm yok sayılır."""
    await run_in_threadpool(_auth, x_token, request)
    _require_token_configured()
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > CAM_REPORT_MAX_BYTES:
            _http_error(413, "rapor çok büyük")
    try:
        raw = json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        _http_error(422, "geçersiz JSON")
    cams = raw.get("cameras") if isinstance(raw, dict) else None
    if not isinstance(raw, dict) or raw.get("schema") != "ppe.camera-config-report/1" or not isinstance(cams, dict) \
            or len(cams) > 256:
        _http_error(422, "geçersiz rapor")
    items = []
    for cid, r in cams.items():
        ver = r.get("version") if isinstance(r, dict) else None
        reason = r.get("reason") if isinstance(r, dict) else None
        if not camhealth.CAMERA_ID.match(str(cid)) or isinstance(ver, bool) or not isinstance(ver, int) \
                or not 1 <= ver < 2**31 or r.get("result") not in ("staged", "failed") \
                or (reason is not None and not (isinstance(reason, str) and CAM_SYNC_REASON.match(reason))) \
                or (r["result"] == "failed") != (reason is not None):
            _http_error(422, "geçersiz rapor")
        items.append((cid, ver, r["result"], reason))

    def apply(s):
        return sum(camconfigs.record_sync(s, *it) for it in items)
    updated = await run_in_threadpool(_cam_write, apply)
    return {"ok": True, "updated": updated, "ignored": len(items) - updated}


@app.get("/healthz")
def health():
    """Canlılık (anonim): yalnız durum. Kamera sayısı vb. işletim bilgisi oturumlu API'lerdedir."""
    return {"status": "ok"}


@app.get("/health/ready")
def health_ready(request: Request):
    """DB erişimi + beklenen Alembic revision. Anonim çağrı yalnız durum alır; ayrıntı (revision) yalnız admin."""
    ok, detail = check_ready()
    if not os.access(SNAP_DIR, os.W_OK):       # ayrıcalıksız süreç snapshot yazamıyorsa hazır DEĞİL (sessiz kayıp yok)
        ok, detail = False, {**detail, "status": "not_ready", "storage": "snapshots_not_writable"}
    try:
        ctx = security.authenticate(request)
    except HTTPException:
        ctx = None
    body = detail if ctx is not None and ctx.at_least("admin") else {"status": detail["status"]}
    return JSONResponse(body, status_code=200 if ok else 503)


# ---------------- geçmiş (PostgreSQL, salt okuma) ----------------
# Durum/sayım tanımları: db/history.py. Bu uçlar canlı RAM durumunu (CAMS/ALERTS) kullanmaz ve değiştirmez.
ACTIVE_WINDOW_SEC = float(os.getenv("ACTIVE_WINDOW_SEC", max(3 * HEARTBEAT_SEC, 60)))
RUN_STATUSES = ("running", "finished", "error", "interrupted", "abandoned", "disconnected")
_SNAP_URL = re.compile(r"^snapshots/alert_[0-9a-f-]{36}\.jpg$")
CameraQ = Query(None, pattern=schemas.CAMERA_ID, max_length=40)
TzQ = Query("UTC", max_length=64, pattern=r"^[A-Za-z0-9_+\-/]+$")


def _bad(loc, msg, typ="value_error"):
    _http_error(422, [{"loc": ["query", loc], "msg": msg, "type": typ}])


def _utc_param(value: Optional[str], loc: str) -> Optional[datetime]:
    """ISO 8601, saat dilimi ZORUNLU (Z veya +03:00); UTC'ye çevrilir. Saat dilimsiz değer belirsizdir -> 422."""
    if value is None or value == "":
        return None
    try:
        dt = datetime.fromisoformat(value) if len(value) <= 40 else None
    except ValueError:
        dt = None
    if dt is None:
        _bad(loc, "ISO 8601 tarih/saat olmalı (ör. 2026-10-28T00:00:00Z)", "datetime_parsing")
    if dt.utcoffset() is None:
        _bad(loc, "saat dilimi belirtilmeli (ör. Z veya +03:00)", "timezone_aware")
    return dt.astimezone(timezone.utc)


def _range_params(date_from, date_to):
    f, t = _utc_param(date_from, "from"), _utc_param(date_to, "to")
    if f is not None and t is not None and f >= t:
        _bad("to", "to, from'dan büyük olmalı")
    return f, t


def _enum_list(values, allowed, loc) -> tuple:
    for v in values:
        if v not in allowed:
            _bad(loc, f"geçersiz değer; izin verilenler: {', '.join(allowed)}", "enum")
    return tuple(dict.fromkeys(values))


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return None if dt is None else dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _num(v):
    return None if v is None else float(v)


def _missing_text(helmet: bool, vest: bool) -> str:
    return " + ".join(x for x, f in ((schemas.HELMET_TEXT, helmet), (schemas.VEST_TEXT, vest)) if f)


def _snapshot(path: Optional[str], images: bool = True, at: Optional[datetime] = None) -> dict:
    """Yalnızca DB'deki doğrulanmış biçimdeki ve diskte gerçekten bulunan dosya için URL verir. images=False
    (viewer rolü): görüntü bağlantısı verilmez, yalnız var olduğu belirtilir (kişisel veri en aza indirme).
    FAZ 03: dosya yoksa ve olay zamanı (at) saklama süresinden eskiyse snapshot_expired (imha edildi), değilse
    snapshot_missing (beklenmeyen eksik dosya)."""
    out = {"snapshot": None, "snapshot_missing": False, "snapshot_restricted": False, "snapshot_expired": False}
    if not path:
        return out
    if not images:
        return {**out, "snapshot_restricted": True}
    if not _SNAP_URL.match(path) or not (SNAP_DIR / path.split("/", 1)[1]).is_file():
        expired = (SNAPSHOT_RETENTION_DAYS is not None and at is not None
                   and (datetime.now(timezone.utc) - at).total_seconds() > SNAPSHOT_RETENTION_DAYS * 86400)
        return {**out, "snapshot_expired": True} if expired else {**out, "snapshot_missing": True}
    return {**out, "snapshot": "/" + path}


def _report_summary(md: Optional[dict]) -> Optional[dict]:
    if not isinstance(md, dict):
        return None
    unclosed = md.get("unclosed_incidents") if isinstance(md.get("unclosed_incidents"), list) else []
    by_reason: dict = {}
    for u in unclosed:
        r = u.get("reason") if isinstance(u, dict) else None
        by_reason[str(r)] = by_reason.get(str(r), 0) + 1
    err = md.get("error")
    return {"unclosed_by_reason": by_reason, "unclosed_overflow": md.get("unclosed_overflow", 0),
            "orphan_events": md.get("orphan_events", 0), "video_time_sec": md.get("video_time_sec"),
            "error": redact_text(err)[:300] if err else None,
            "end_reason": md.get("end_reason") if md.get("end_reason") in schemas.END_REASONS else None}


def _source_out(r: dict) -> dict:
    """camera_name: RUN'ın kendi (donmuş) kaynak etiketi; eski kayıtlarda None ve source_verified=False.
    camera_current_name: kameranın bugünkü adı (geçmiş kayda ait olduğu iddia edilmez)."""
    return {"camera_name": r["source_label"], "camera_current_name": r["camera_current_name"],
            "source_verified": r["source_label"] is not None, "source_kind": r["source_kind"],
            "source_ref": r["source_ref"]}


def _review_out(r: dict, detail: bool) -> dict:
    """İnsan inceleme durumu (yaşam döngüsü 'status' alanından ayrı). detail=False (viewer): karar sonucu ve zamanı;
    inceleyen adı, not ve etiketleme adaylığı yalnız supervisor+. İnceleme operasyonel bir karardır, teknik ayrıntı
    değildir: ctx.technical filtresi (FAZ 10-A.7) 'review' alanını çıkarmaz."""
    out = {"status": r["review_status"], "version": r["review_version"], "reviewed_at": _iso(r["reviewed_at"])}
    if detail:
        out.update(reviewed_by=r["reviewed_by_username"], note=r["review_note"],
                   annotation_candidate=r["annotation_candidate"])
    return out


# Admin dışı rolde geçmiş kayıtlarından çıkarılan teknik alanlar (ctx.technical).
INCIDENT_TECH_KEYS = ("source_kind", "source_ref", "run_id", "track_id", "video_first_sec", "video_last_sec",
                      "event_count", "ongoing_count")
TIMELINE_TECH_KEYS = ("event_id", "ingested_at", "video_time_sec", "box")


def _strip(d: dict, keys: tuple) -> dict:
    return {k: v for k, v in d.items() if k not in keys}


def _incident_out(r: dict, images: bool = True, technical: bool = True) -> dict:
    out = _incident_full(r, images)
    return out if technical else _strip(out, INCIDENT_TECH_KEYS)


def _incident_full(r: dict, images: bool = True) -> dict:
    return {"incident_id": str(r["incident_id"]), "camera_id": r["camera_id"], **_source_out(r),
            "run_id": str(r["run_id"]), "track_id": r["pid"],
            "status": r["status"], "status_reason": r["status_reason"], "verified": r["verified"],
            "started_at": _iso(r["started_at"]), "ended_at": _iso(r["ended_at"]),
            "last_event_at": _iso(r["last_event_at"]),
            "duration_sec": (round((r["ended_at"] - r["started_at"]).total_seconds(), 1)
                             if r["ended_at"] is not None else None),
            "video_first_sec": _num(r["video_first_sec"]), "video_last_sec": _num(r["video_last_sec"]),
            "missing_helmet": r["missing_helmet"], "missing_vest": r["missing_vest"],
            "missing": _missing_text(r["missing_helmet"], r["missing_vest"]),
            "missing_at_start": _missing_text(r["start_missing_helmet"], r["start_missing_vest"]),
            "event_count": r["event_count"], "ongoing_count": r["ongoing_count"],
            **_snapshot(r["snapshot_path"], images, r["started_at"]), "review": _review_out(r, images)}


def _run_out(r: dict) -> dict:
    return {"run_id": str(r["run_id"]), "camera_id": r["camera_id"], **_source_out(r),
            "loop_no": r["loop_no"], "status": r["status"], "liveness": r["liveness"],
            "started_at": _iso(r["started_at"]), "finished_at": _iso(r["finished_at"]),
            "last_seen_at": _iso(r["last_seen_at"]), "fps": _num(r["fps"]), "width": r["width"],
            "height": r["height"], "person_count": r["person_count"],
            "persons_with_violation": r["persons_with_violation"], "incident_count": r["incident_count"],
            "verified_incidents": r["verified_incidents"], "event_count": r["event_count"],
            "report": _report_summary(r["report_metadata"])}


def _read(fn, *args, **kwargs):
    """Salt-okunur DB çağrısı; DB hatası -> 503 (adres/parola mesaja girmez)."""
    try:
        with get_session() as s:
            return fn(s, *args, **kwargs)
    except history.BadCursor:
        _bad("cursor", "geçersiz cursor")
    except (SQLAlchemyError, RuntimeError) as exc:
        _rlog("db_read", f"UYARI: geçmiş sorgusu başarısız ({type(exc).__name__}); 503 dönülüyor.")
        _http_error(503, "veritabanı şu an kullanılamıyor; tekrar deneyin")


def _check_tz(tz: str):
    if tz != "UTC" and not _read(history.valid_timezone, tz):
        _bad("tz", "bilinmeyen saat dilimi (ör. UTC, Europe/Istanbul)")


@app.get("/api/history/incidents")
def history_incidents(camera_id: Optional[str] = CameraQ, run_id: Optional[uuid.UUID] = None,
                      date_from: Optional[str] = Query(None, alias="from"),
                      date_to: Optional[str] = Query(None, alias="to"),
                      status: list[str] = Query([]), equipment: Optional[str] = None,
                      review_status: list[str] = Query([]),
                      limit: int = Query(50, ge=1, le=200), cursor: Optional[str] = Query(None, max_length=200),
                      ctx: AuthCtx = Depends(require("viewer"))):
    f, t = _range_params(date_from, date_to)
    statuses = _enum_list(status, history.STATUSES, "status")
    review_statuses = _enum_list(review_status, reviews.REVIEW_STATUSES, "review_status")
    if equipment is not None:
        _enum_list([equipment], history.EQUIPMENT, "equipment")
    res = _read(history.list_incidents, camera_id=camera_id, run_id=run_id, date_from=f, date_to=t,
                statuses=statuses, equipment=equipment, limit=limit, cursor=cursor,
                active_window=ACTIVE_WINDOW_SEC, camera_scope=ctx.scope, review_statuses=review_statuses)
    images = ctx.at_least("supervisor")
    return {"items": [_incident_out(r, images, ctx.technical) for r in res["items"]], "total": res["total"],
            "next_cursor": res["next_cursor"], "limit": limit}


@app.get("/api/history/incidents/{incident_id}")
def history_incident(incident_id: uuid.UUID, ctx: AuthCtx = Depends(require("viewer"))):
    r = _read(history.get_incident, incident_id, active_window=ACTIVE_WINDOW_SEC, camera_scope=ctx.scope)
    images = ctx.at_least("supervisor")
    if r is None:                               # yok VEYA kapsam dışı: aynı yanıt (varlık bilgisi sızmaz)
        raise HTTPException(status_code=404, detail="incident bulunamadı")
    md = r["report_metadata"] if isinstance(r["report_metadata"], dict) else {}
    unclosed = next((u for u in md.get("unclosed_incidents") or []
                     if isinstance(u, dict) and u.get("incident_id") == str(r["incident_id"])), None)
    timeline = [{"event_id": str(e["event_id"]), "type": e["event_type"],
                 "occurred_at": _iso(e["occurred_at"]), "ingested_at": _iso(e["ingested_at"]),
                 "video_time_sec": _num(e["video_time_sec"]),
                 "missing": _missing_text(e["missing_helmet"], e["missing_vest"]),
                 **({"helmet_rate": e["helmet_rate"], "vest_rate": e["vest_rate"]} if ctx.model_scores else {}),
                 "box": e["box"], **_snapshot(e["snapshot_path"], images, e["occurred_at"])} for e in r["timeline"]]
    camera = {"id": r["camera_id"], "name": r["source_label"], "current_name": r["camera_current_name"]}
    if not ctx.technical:                       # user/viewer: run, kapanış nedeni ve olay teknik alanları yok
        return {**_incident_out(r, images, False), "camera": camera,
                "timeline": [_strip(e, TIMELINE_TECH_KEYS) for e in timeline],
                "timeline_truncated": r["timeline_truncated"]}
    return {**_incident_out(r, images),
            "camera": camera,
            "run": {"id": str(r["run_id"]), "status": r["run_status"], "loop_no": r["loop_no"],
                    "started_at": _iso(r["run_started_at"]), "finished_at": _iso(r["run_finished_at"]),
                    "last_seen_at": _iso(r["run_last_seen_at"])},
            "unclosed": ({"reason": unclosed.get("reason"), "video_time_sec": unclosed.get("t")}
                         if unclosed else None),
            "timeline": timeline,
            "timeline_truncated": r["timeline_truncated"]}


# ---------------- insan incelemesi (FAZ 10-A.6; karar yalnız yetkili kullanıcıdan gelir, otomatik atanmaz) ------
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str = Field(max_length=24)
    expected_version: int = Field(ge=0, le=1_000_000)       # istemcinin gördüğü version; UNREVIEWED = 0
    request_id: uuid.UUID                                    # tekrar gönderimde aynı değer (idempotency)
    note: Optional[str] = Field(None, max_length=reviews.NOTE_MAX)
    annotation_candidate: bool = False


def _review_state(r: dict, detail: bool = True) -> dict:
    return _review_out({"review_status": r["status"], "review_version": r["version"], "reviewed_at": r["reviewed_at"],
                        "reviewed_by_username": r["reviewed_by_username"], "review_note": r["note"],
                        "annotation_candidate": r["annotation_candidate"]}, detail)


def _review_scope(incident_id: uuid.UUID, ctx: AuthCtx) -> str:
    cam = _read(reviews.incident_camera, incident_id)
    if cam is None or not ctx.camera_ok(cam):            # yok VEYA kapsam dışı: aynı yanıt
        raise HTTPException(status_code=404, detail="incident bulunamadı")
    return cam


@app.post("/api/history/incidents/{incident_id}/review")
def review_incident(incident_id: uuid.UUID, body: ReviewIn, request: Request,
                    ctx: AuthCtx = Depends(require_csrf("supervisor"))):
    """İnsan inceleme kararı. 200: kaydedildi (veya aynı request_id ile önceden kaydedilmiş: replayed=true).
    409: expected_version güncel değil (güncel durum döner). 422: geçersiz karar/geçiş. 404: yok veya kapsam dışı."""
    note = (body.note or "").strip() or None
    if note is not None and _CONTROL.search(note):
        _http_error(422, [{"loc": ["body", "note"], "msg": "not kontrol karakteri içeremez", "type": "value_error"}])
    try:
        cam = _review_scope(incident_id, ctx)
    except HTTPException:
        security.audit("incident_review", "denied", conn=request, user_id=ctx.user_id,
                       detail={"reason": "not_found_or_out_of_scope", "incident_id": str(incident_id)})
        raise
    ip = security.client_ip(request)

    def run(s):
        res = reviews.decide(s, incident_id, status=body.status, expected_version=body.expected_version,
                             reviewer_id=ctx.user_id, request_id=body.request_id, note=note,
                             annotation_candidate=body.annotation_candidate)
        if not res["replayed"]:                       # karar ve denetim kaydı aynı transaction'da
            auth_store.audit(s, "incident_review", "success", user_id=ctx.user_id, ip=ip,
                             detail={"incident_id": str(incident_id), "camera_id": cam,
                                     "review_status": res["review"]["status"],
                                     "previous_status": res["previous_status"], "version": res["review"]["version"]})
        return res

    def invalid(exc: reviews.ReviewError):
        security.audit("incident_review", "failure", conn=request, user_id=ctx.user_id,
                       detail={"reason": exc.code, "incident_id": str(incident_id)})
        _http_error(422, [{"loc": ["body", exc.field], "msg": str(exc), "type": exc.code}])

    try:
        with get_session() as s, s.begin():
            res = run(s)
    except reviews.ReviewError as exc:
        invalid(exc)
    except (reviews.ReviewConflict, IntegrityError) as exc:
        # eşzamanlı aynı request_id: ilk istek kazandıysa sonucu yeniden döndür
        try:
            again = _read(reviews.replay, incident_id, body.request_id, body.status)
        except reviews.ReviewError as err:                # aynı anahtar eşzamanlı olarak başka kararla kullanıldı
            invalid(err)
        if again is not None:
            return {"incident_id": str(incident_id), "review": _review_state(again), "replayed": True}
        cur = exc.current if isinstance(exc, reviews.ReviewConflict) else _read(reviews.current, incident_id)
        security.audit("incident_review", "failure", conn=request, user_id=ctx.user_id,
                       detail={"reason": "version_conflict", "incident_id": str(incident_id)})
        _http_error(409, {"code": "version_conflict", "msg": "karar başka bir kullanıcı tarafından değiştirildi; "
                                                             "güncel durumu inceleyip yeniden gönderin",
                          "current": _review_state(cur)})
    except (SQLAlchemyError, RuntimeError):
        _rlog("db_review", "UYARI: inceleme kararı yazılamadı; 503 dönülüyor.")
        _http_error(503, "veritabanı şu an kullanılamıyor; tekrar deneyin")
    return {"incident_id": str(incident_id), "review": _review_state(res["review"]), "replayed": res["replayed"]}


@app.get("/api/history/incidents/{incident_id}/reviews")
def review_history(incident_id: uuid.UUID, ctx: AuthCtx = Depends(require("supervisor"))):
    """Karar geçmişi (yalnız ekleme; en eski önce). Notlar ve inceleyen adları içerdiği için supervisor+."""
    _review_scope(incident_id, ctx)
    cur = _read(reviews.current, incident_id)
    return {"incident_id": str(incident_id), "current": _review_state(cur),
            "history": [{"version": h["version"], "status": h["status"], "previous_status": h["previous_status"],
                         "reviewed_by": h["reviewer"], "decided_at": _iso(h["decided_at"]), "note": h["note"],
                         "annotation_candidate": h["annotation_candidate"]}
                        for h in _read(reviews.history, incident_id)]}


@app.get("/api/history/summary")
def history_summary(camera_id: Optional[str] = CameraQ, run_id: Optional[uuid.UUID] = None,
                    date_from: Optional[str] = Query(None, alias="from"),
                    date_to: Optional[str] = Query(None, alias="to"), tz: str = TzQ,
                    ctx: AuthCtx = Depends(require("viewer"))):
    f, t = _range_params(date_from, date_to)
    _check_tz(tz)
    res = _read(history.summary, camera_id=camera_id, run_id=run_id, date_from=f, date_to=t, tz=tz,
                active_window=ACTIVE_WINDOW_SEC, camera_scope=ctx.scope)
    if not ctx.technical:                       # ham olay kaydı sayıları (başlangıç/sürüyor/bitiş) teknik ayrıntıdır
        res = {**_strip(res, ("events",)), "by_camera": [_strip(c, ("events",)) for c in res["by_camera"]]}
    return {**res, "filters": {"camera_id": camera_id, "run_id": str(run_id) if run_id else None,
                               "from": _iso(f), "to": _iso(t), "tz": tz}}


@app.get("/api/history/cameras")
def history_cameras(ctx: AuthCtx = Depends(require("viewer"))):
    rows = [{"id": c["id"], "name": c["name"], "source_kind": c["source_kind"], "created_at": _iso(c["created_at"]),
             "last_seen_at": _iso(c["last_seen_at"]), "run_count": c["run_count"],
             "last_run_started_at": _iso(c["last_run_started_at"]), "live_runs": c["live_runs"],
             "incident_count": c["incident_count"], "event_count": c["event_count"]}
            for c in _read(history.list_cameras, active_window=ACTIVE_WINDOW_SEC, camera_scope=ctx.scope)]
    if ctx.technical:
        return rows
    return [{k: c[k] for k in ("id", "name", "last_seen_at", "incident_count")} for c in rows]


@app.get("/api/history/runs")
def history_runs(camera_id: Optional[str] = CameraQ, date_from: Optional[str] = Query(None, alias="from"),
                 date_to: Optional[str] = Query(None, alias="to"), status: list[str] = Query([]),
                 limit: int = Query(50, ge=1, le=200), cursor: Optional[str] = Query(None, max_length=200),
                 ctx: AuthCtx = Depends(require("admin"))):           # run raporları teknik ayrıntı: yalnız admin
    f, t = _range_params(date_from, date_to)
    statuses = _enum_list(status, RUN_STATUSES, "status")
    res = _read(history.list_runs, camera_id=camera_id, date_from=f, date_to=t, statuses=statuses, limit=limit,
                cursor=cursor, active_window=ACTIVE_WINDOW_SEC, camera_scope=ctx.scope)
    return {"items": [_run_out(r) for r in res["items"]], "total": res["total"],
            "next_cursor": res["next_cursor"], "limit": limit}


@app.get("/api/history/runs/{run_id}")
def history_run(run_id: uuid.UUID, ctx: AuthCtx = Depends(require("admin"))):
    r = _read(history.get_run, run_id, active_window=ACTIVE_WINDOW_SEC, camera_scope=ctx.scope)
    if r is None:
        raise HTTPException(status_code=404, detail="run bulunamadı")
    return {**_run_out(r), "incidents_by_status": r["incidents_by_status"],
            "persons": [{"track_id": p["pid"], "first_sec": _num(p["first_sec"]), "last_sec": _num(p["last_sec"]),
                         "observations": p["observations"],
                         **({"helmet_rate": p["helmet_rate"], "vest_rate": p["vest_rate"]} if ctx.model_scores else {}),
                         "ever_violation": p["ever_violation"], "updated_at": _iso(p["updated_at"])}
                        for p in r["persons"]]}