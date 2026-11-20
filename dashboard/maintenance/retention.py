"""Saklama süresi dolan ihlal görüntülerinin (snapshot) imhası — FAZ 03 (KVKK, R-07).
VARSAYILAN: KAPALI. Süre tanımlı değilse yalnız rapor verir; hiçbir modda süre kendiliğinden seçilmez.

    python -m maintenance.retention [--days N] [--json]                       # DRY RUN: ne imha edilirdi
    python -m maintenance.retention --days N --apply --confirm <adet>         # elle imha (adet = DRY RUN'daki sayı)
    python -m maintenance.retention --auto                                    # zamanlayıcı için (aşağıya bakın)

Saklama süresi (gün) veri sorumlusunun / hukuk biriminin kararıdır: --days ya da SNAPSHOT_RETENTION_DAYS. En az 1.

Kurallar
- Yalnız DB'de violation_events.snapshot_path ile anılan 'snapshots/alert_<uuid>.jpg' dosyaları değerlendirilir
  (snapshot_path tekildir: her görüntü tek olaya aittir). Olay zamanı kesimden (DB saati: now() - N gün) eskiyse
  dosya imha edilir.
- Sembolik bağ, normal olmayan dosya ve snapshots/ dışına çözülen yol atlanır. Eski biçimli adlara dokunulmaz.
- Silmeden hemen önce adaylar AYNI kesimle DB'de yeniden denetlenir (bu arada kaydı değişen dosya korunur).
- DB satırları silinmez ve değişmez (uygulama rolünde DELETE yoktur; sayımlar, durumlar, olay geçmişi ve insan
  inceleme kararları korunur). Yol kayıtta kalır, dosya yoktur; API bunu 'snapshot_expired' olarak bildirir.
- İmha kaydı: her uygulama audit_log'a 'retention_purge' olarak yazılır (süre, kesim, imha edilen/başarısız adet,
  bayt, en eski/en yeni görüntü zamanı). Dosya adları ve görüntü içeriği kayda yazılmaz.

Otomatik mod (--auto): yalnız RETENTION_AUTO=1 VE SNAPSHOT_RETENTION_DAYS tanımlıysa siler; --days kabul etmez.
Aday sayısı RETENTION_AUTO_MAX'ı (varsayılan 5000) aşarsa HİÇBİR ŞEY silmez ve hata verir: ilk büyük imha ya da
beklenmedik bir artış (yanlış saat, yanlış süre) elle, --confirm ile yapılır. Zamanlayıcı örneği: docs/DATABASE.md.

Kapsam dışı: yedek klasörlerindeki görüntüler (yedek rotasyonu ayrı kural; eski bir yedekten geri dönüş imha edilmiş
görüntüleri geri getirir — geri dönüşten sonra bu araç yeniden çalıştırılmalı) ve olay kayıtlarının silinmesi."""
import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from sqlalchemy import text

from auth import store
from db.session import get_session

MIN_DAYS, MAX_DAYS = 1, 3650
AUTO_MAX_DEFAULT = 5000
SNAP_PATH_RE = re.compile(r"^snapshots/(alert_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jpg)$")
EXPIRED = """
SELECT snapshot_path, min(occurred_at) AS first_at, max(occurred_at) AS last_at
FROM violation_events WHERE snapshot_path IS NOT NULL
GROUP BY snapshot_path HAVING max(occurred_at) < :cutoff
"""


class RetentionError(RuntimeError):
    """Yapılandırma veya onay hatası; hiçbir dosya silinmemiştir."""


def parse_days(value) -> int:
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError):
        raise RetentionError(f"saklama süresi tam sayı (gün) olmalı: {value!r}") from None
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise RetentionError(f"saklama süresi {MIN_DAYS}–{MAX_DAYS} gün arasında olmalı: {days}")
    return days


def configured_days() -> int | None:
    """SNAPSHOT_RETENTION_DAYS (boş = tanımlı değil). Geçersiz değer hata verir (sessizce yok sayılmaz)."""
    raw = os.getenv("SNAPSHOT_RETENTION_DAYS", "").strip()
    return parse_days(raw) if raw else None


def _iso(v):
    return v.isoformat() if isinstance(v, datetime) else v


def plan(s, data_dir: Path, days: int) -> dict:
    """Ne imha edilirdi (dosya değişmez). Kesim DB saatiyle bir kez hesaplanır ve uygulamada aynen kullanılır."""
    cutoff = s.execute(text("SELECT now() - make_interval(days => :d)"), {"d": days}).scalar()
    snap_dir = (data_dir / "snapshots").resolve()
    out = {"days": days, "cutoff": cutoff, "snapshot_dir": str(snap_dir), "delete": [], "bytes": 0,
           "already_gone": 0, "skipped_unsafe": 0, "first_at": None, "last_at": None}
    for path, first_at, last_at in s.execute(text(EXPIRED), {"cutoff": cutoff}):
        m = SNAP_PATH_RE.match(path or "")
        f = snap_dir / m.group(1) if m else None
        if f is None or f.is_symlink() or (f.exists() and (not f.is_file() or f.resolve().parent != snap_dir)):
            out["skipped_unsafe"] += 1
            continue
        if not f.exists():
            out["already_gone"] += 1                    # önceki imha veya eksik dosya: tekrar sayılmaz
            continue
        out["delete"].append({"name": m.group(1), "path": path, "bytes": f.stat().st_size, "last_at": last_at})
        out["bytes"] += f.stat().st_size
        out["first_at"] = first_at if out["first_at"] is None else min(out["first_at"], first_at)
        out["last_at"] = last_at if out["last_at"] is None else max(out["last_at"], last_at)
    return out


def apply(s, data_dir: Path, p: dict, *, mode: str) -> dict:
    """p: plan() sonucu. Aynı kesimle DB'de yeniden denetler, dosyaları siler, imha kaydını yazar. Çağıranın
    transaction'ında çalışır (audit kaydı onunla commit edilir)."""
    snap_dir = Path(p["snapshot_dir"])
    still = {r[0] for r in s.execute(text(EXPIRED), {"cutoff": p["cutoff"]})}
    deleted, failed, freed, kept_new = 0, 0, 0, 0
    for item in p["delete"]:
        f = snap_dir / item["name"]
        if item["path"] not in still:                   # bu arada kayıt değişti (artık kesimin ötesinde değil)
            kept_new += 1
            continue
        try:
            if f.is_symlink() or not f.is_file() or f.resolve().parent != snap_dir:
                failed += 1
                continue
            size = f.stat().st_size
            f.unlink()
            deleted += 1
            freed += size
        except OSError:
            failed += 1
    res = {"mode": mode, "days": p["days"], "cutoff": _iso(p["cutoff"]), "deleted": deleted, "failed": failed,
           "kept_changed": kept_new, "bytes_freed": freed, "already_gone": p["already_gone"],
           "skipped_unsafe": p["skipped_unsafe"], "first_at": _iso(p["first_at"]), "last_at": _iso(p["last_at"])}
    store.audit(s, "retention_purge", "failure" if failed else "success",
                detail={"reason": mode, "threshold_days": p["days"], "cutoff": res["cutoff"], "count": deleted,
                        "failed": failed, "bytes": freed, "first_at": res["first_at"], "last_at": res["last_at"]})
    return res


def summary(p: dict) -> dict:
    return {"mode": "DRY RUN (hiçbir dosya silinmedi)", "days": p["days"], "cutoff": _iso(p["cutoff"]),
            "would_delete": len(p["delete"]), "bytes": p["bytes"], "already_gone": p["already_gone"],
            "skipped_unsafe": p["skipped_unsafe"], "first_at": _iso(p["first_at"]), "last_at": _iso(p["last_at"])}


def run(argv=None, data_dir: Path | None = None) -> tuple[int, dict]:
    ap = argparse.ArgumentParser(prog="python -m maintenance.retention")
    ap.add_argument("--days", default=None, help="saklama süresi (gün); yoksa SNAPSHOT_RETENTION_DAYS")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm", type=int, default=-1)
    ap.add_argument("--auto", action="store_true", help="zamanlayıcı modu (RETENTION_AUTO=1 gerekir)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    data_dir = data_dir or Path(os.getenv("DATA_DIR", "/data"))
    try:
        if a.auto:
            if a.days is not None or a.apply or a.confirm != -1:
                raise RetentionError("--auto yalnız ortamdaki ayarlarla çalışır (--days/--apply/--confirm verilmez)")
            if os.getenv("RETENTION_AUTO", "").strip() != "1":
                return 0, {"mode": "KAPALI", "note": "RETENTION_AUTO=1 değil; otomatik imha yapılmadı"}
            days = configured_days()
            if days is None:
                raise RetentionError("RETENTION_AUTO=1 ama SNAPSHOT_RETENTION_DAYS tanımlı değil; hiçbir şey silinmedi")
            try:
                cap = int(os.getenv("RETENTION_AUTO_MAX", "").strip() or AUTO_MAX_DEFAULT)
            except ValueError:
                raise RetentionError("RETENTION_AUTO_MAX tam sayı olmalı; hiçbir şey silinmedi") from None
            if cap < 1:
                raise RetentionError("RETENTION_AUTO_MAX en az 1 olmalı; hiçbir şey silinmedi")
        else:
            days = parse_days(a.days) if a.days is not None else configured_days()
            if days is None:
                if a.apply:
                    raise RetentionError("saklama süresi tanımlı değil (--days veya SNAPSHOT_RETENTION_DAYS); "
                                         "hiçbir şey silinmedi")
                return 0, {"mode": "KAPALI", "note": "Saklama süresi tanımlı değil (SNAPSHOT_RETENTION_DAYS). Süre "
                           "veri sorumlusunun kararıdır; araç bu durumda hiçbir dosya silmez."}
        with get_session() as s, s.begin():
            p = plan(s, data_dir, days)
            n = len(p["delete"])
            if a.auto:
                if n > cap:
                    raise RetentionError(f"otomatik imha durdu: {n} aday, sınır RETENTION_AUTO_MAX={cap}. Hiçbir "
                                         f"şey silinmedi; elle inceleyip --days {days} --apply --confirm {n} kullanın")
                return 0, apply(s, data_dir, p, mode="auto")
            if not a.apply:
                return 0, summary(p)
            if a.confirm != n:
                raise RetentionError(f"onay uyuşmuyor: {n} dosya imha edilecek, --confirm {a.confirm} verildi. "
                                     "Hiçbir şey silinmedi")
            return 0, apply(s, data_dir, p, mode="manual")
    except RetentionError as exc:
        return 2, {"error": str(exc)}


def main(argv=None) -> int:
    code, res = run(argv)
    if "--json" in (argv if argv is not None else sys.argv[1:]):
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    else:
        for k, v in res.items():
            print(f"{k}: {v}", file=sys.stderr if code else sys.stdout)
        if res.get("would_delete"):
            print(f"Uygulamak için: python -m maintenance.retention --days {res['days']} --apply "
                  f"--confirm {res['would_delete']}")
    return code


if __name__ == "__main__":
    sys.exit(main())
