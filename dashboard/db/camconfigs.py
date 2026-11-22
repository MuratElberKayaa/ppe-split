"""FAZ 06-C camera_configs erişimi (0008). Silme yok; pasifleştirme desired_enabled=false. Kimlik bilgisi yok.

revision: iyimser kilit — her değişiklik `WHERE revision = :beklenen` ile yapılır; eşzamanlı düzenleme Conflict.
config_version: yalnız dedektörü ilgilendiren alan değişince (ad, kaynak, kimlik bilgisi gereksinimi, etkin/pasif) +1;
saha/bölüm gibi yalnız gösterim alanları sürüm artırmaz (gereksiz 'beklemede' durumu oluşmaz)."""
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import Camera, CameraConfig

CC = CameraConfig.__table__
CAM = Camera.__table__
DETECTOR_FIELDS = ("display_name", "source_scheme", "source_host", "source_port", "source_path", "credential_required",
                   "desired_enabled")
EDITABLE = DETECTOR_FIELDS + ("site",)


class Conflict(RuntimeError):
    def __init__(self, current_revision: int | None):
        super().__init__("revision")
        self.current_revision = current_revision


class Duplicate(RuntimeError):
    """kind: 'managed' (kamera zaten yönetiliyor) | 'source' (aynı kaynak başka kimlikte)."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def _row(r) -> dict | None:
    return dict(r) if r is not None else None


def all_configs(s: Session) -> dict:
    return {r["camera_id"]: dict(r) for r in s.execute(select(CC)).mappings()}


def get(s: Session, cid: str) -> dict | None:
    return _row(s.execute(select(CC).where(CC.c.camera_id == cid)).mappings().first())


def create(s: Session, cid: str, fields: dict, user_id: int) -> dict:
    """Yeni kamera veya .env ile tanımlı mevcut kamerayı yönetime alma (aynı kimlik: geçmiş kayıtlar korunur)."""
    if get(s, cid) is not None:
        raise Duplicate("managed")
    s.execute(insert(Camera).values(id=cid, name=fields["display_name"], source_kind="rtsp")
              .on_conflict_do_nothing(index_elements=[Camera.id]))
    try:
        with s.begin_nested():
            row = s.execute(insert(CameraConfig).values(camera_id=cid, updated_by=user_id, **fields)
                            .returning(*CC.c)).mappings().one()
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise Duplicate("source") from None
        raise
    return dict(row)


def update_config(s: Session, cid: str, expected_revision: int, changes: dict, user_id: int) -> tuple[dict, list]:
    """Döner: (yeni satır, değişen alan adları). Değişiklik yoksa satır aynen döner (sürüm artmaz)."""
    cur = get(s, cid)
    if cur is None:
        raise LookupError(cid)
    if cur["revision"] != expected_revision:
        raise Conflict(cur["revision"])
    changed = [k for k, v in changes.items() if k in EDITABLE and cur[k] != v]
    if not changed:
        return cur, []
    bump = 1 if any(k in DETECTOR_FIELDS for k in changed) else 0
    try:
        with s.begin_nested():
            row = s.execute(update(CameraConfig).where(CC.c.camera_id == cid, CC.c.revision == expected_revision)
                            .values(**{k: changes[k] for k in changed}, revision=CC.c.revision + 1,
                                    config_version=CC.c.config_version + bump, updated_at=func.now(),
                                    updated_by=user_id).returning(*CC.c)).mappings().first()
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise Duplicate("source") from None
        raise
    if row is None:                                       # arada başka biri değiştirdi
        raise Conflict((get(s, cid) or {}).get("revision"))
    return dict(row), changed


def record_sync(s: Session, cid: str, version: int, result: str, reason: str | None) -> bool:
    """Dedektör bilgisayarından gelen sync sonucu. Gelecekteki (istenenden büyük) ve eskimiş (son bildirilenden küçük)
    sürümler yok sayılır (tekrar/geri yükleme). Döner: güncellendi mi."""
    r = s.execute(update(CameraConfig).where(
        CC.c.camera_id == cid, CC.c.config_version >= version,
        (CC.c.sync_version.is_(None)) | (CC.c.sync_version <= version))
        .values(sync_version=version, sync_result=result, sync_reason=reason, sync_at=func.now()))
    return r.rowcount == 1


def record_test(s: Session, cid: str, result: str) -> None:
    s.execute(update(CameraConfig).where(CC.c.camera_id == cid).values(test_at=func.now(), test_result=result))
