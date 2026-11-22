"""FAZ 06-D kamera kimlik bilgisi işlemleri — `python camconfig.py <komut>` alt komutlarının uygulaması.

  set-credential <kimlik> [--username U]     parola görünmez girilir (getpass; komut satırına/geçmişe yazılmaz),
                                             iki kez sorulur, depodan geri okunarak doğrulanır
  credential-status                          yalnız meta veri: kayıt var/yok/bozuk/erişilemez, son güncelleme, .env kopyası
  remove-credential <kimlik>                 kamera kimliği aynen yazılarak onaylanır; önce denetim kaydı, geri alınamaz
  migrate-credentials [--apply]              detector/.env CAMERA_CRED_* -> güvenli depo; varsayılan KURU ÇALIŞTIRMA.
                                             Uygulamada her kayıt depodan geri okunur; tek hata -> depoda yapılanlar
                                             geri alınır. .env DEĞİŞMEZ (otomatik silinmez, kopyalanmaz).
  clean-env-credentials [--apply]            AYRI ve onaylı: .env'den CAMERA_CRED_* satırlarını kaldırır — yalnız
                                             dosya CAMERA_CREDENTIAL_SOURCE=store diyorsa ve her kayıt depoda AYNI ise.
                                             Düz metin yedek kopya OLUŞTURMAZ; dosya izinleri korunur (ReplaceFileW).

Hiçbir çıktı, rapor veya denetim kaydı parola, kullanıcı adı ya da tam kamera adresi içermez. Denetim kaydı:
%LOCALAPPDATA%\\PPE-Detector\\credentials\\credential-audit.jsonl (yalnız kullanıcıya açık klasör)."""
import getpass
import hmac
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import camconfig as cc
import credstore
import detector_env

CONFIRM_MIGRATE, CONFIRM_CLEAN = "TAŞI", "SİL"


@dataclass
class IO:
    ask: object = input
    secret: object = getpass.getpass
    out: object = field(default=print)


def audit_dir() -> Path:
    v = os.getenv("PPE_CREDENTIAL_AUDIT_DIR")
    if v:
        return Path(v)
    if os.name == "nt":
        return Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "PPE-Detector" / "credentials"
    return Path.home() / ".cache" / "ppe-detector" / "credentials"


def _ensure_dir() -> Path:
    d = audit_dir()
    if not d.exists():
        d.mkdir(parents=True, exist_ok=True)
        try:
            import procutil
            procutil.restrict_dir(d)
        except Exception:                                    # noqa: BLE001 — izin kısıtlama en iyi çaba (outbox kuralı)
            pass
    return d


def audit(action: str, camera_id, result: str, **extra) -> None:
    """Yalnız eylem, kamera kimliği, sonuç, Windows hesabı ve sayılar. Yazılamazsa OSError (çağıran karar verir)."""
    rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "action": action, "camera_id": camera_id,
           "result": result, "os_user": getpass.getuser(), **extra}
    with open(_ensure_dir() / "credential-audit.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _account() -> str:
    dom = os.getenv("USERDOMAIN")
    return f"{dom}\\{getpass.getuser()}" if dom else getpass.getuser()


def _store(io, store):
    if store is not None:
        return store
    try:
        return credstore.open_store()
    except credstore.CredentialError as exc:
        io.out(f"HATA: güvenli depo kullanılamıyor ({exc.code}). Windows dışı platformlarda güvenli depo bu sürümde "
               "desteklenmez.")
        return None


def _managed(env=None) -> dict:
    p = cc.config_path(env) or cc.HERE / "cameras.json"
    try:
        return {c["camera_id"]: c for c in cc.read_file(p)}
    except cc.ConfigError:
        return {}


# ---------------------------------------------------------------- set / status / remove
def set_credential(cid: str, username=None, io: IO | None = None, store=None) -> int:
    io = io or IO()
    if not credstore.CAMERA_ID.match(cid or ""):
        io.out("HATA: geçersiz kamera kimliği.")
        return 2
    store = _store(io, store)
    if store is None:
        return 2
    managed = _managed()
    if managed and cid not in managed:
        io.out(f"UYARI: '{cid}' bu bilgisayardaki kamera yapılandırmasında yok (yazım hatası olabilir).")
    info = store.info(cid)
    if info["error"] == "store_unavailable":
        io.out("HATA: depo bu hesap için erişilemez (store_unavailable).")
        return 2
    rotate = bool(info["exists"])
    if rotate and io.ask(f"'{cid}' için kayıt var (son güncelleme {info['updated_at']}). Değiştirilsin mi? "
                         "(evet/hayır): ").strip().lower() != "evet":
        io.out("İptal edildi; kayıt değişmedi.")
        return 1
    user = (username if username is not None else io.ask("Kamera kullanıcı adı: ")).strip()
    pw = io.secret("Parola (ekranda görünmez): ")
    pw2 = io.secret("Parola (tekrar): ")
    try:
        if not hmac.compare_digest(pw.encode("utf-8"), pw2.encode("utf-8")):
            io.out("HATA: parolalar eşleşmedi; kayıt değişmedi.")
            return 1
        store.put(cid, user, pw)
        ok = store.get(cid) == (user, pw)
    except credstore.CredentialError as exc:
        io.out(f"HATA: kayıt yazılamadı ({exc.code}); kayıt değişmedi veya eski hâlinde.")
        return 2
    finally:
        pw = pw2 = None
    if not ok:
        io.out("HATA: kayıt depodan geri okunarak doğrulanamadı.")
        return 2
    try:
        audit("rotate" if rotate else "set", cid, "ok")
    except OSError:
        io.out("UYARI: denetim kaydı yazılamadı.")
    io.out(f"Kaydedildi: kamera '{cid}', depo {store.name}, Windows hesabı {_account()}. Dedektör bu kaydı yalnız AYNI "
           "hesapla çalıştığında okuyabilir. Uygulamak için dedektörü yeniden başlatın (otomatik yeniden başlatma yok).")
    if cc.credential_source() != "store":
        io.out("NOT: CAMERA_CREDENTIAL_SOURCE=store tanımlanana kadar dedektör .env kaynağını kullanır.")
    return 0


def credential_status(io: IO | None = None, store=None) -> int:
    io = io or IO()
    env = cc._env()
    try:
        mode = cc.credential_source(env)
    except cc.ConfigError as exc:
        io.out(f"HATA: {exc.code}")
        return 2
    io.out(f"Kimlik bilgisi kaynağı: {mode}  |  Windows hesabı: {_account()}")
    try:
        store = store or credstore.open_store()
        ids = set(store.list_ids())
        io.out(f"Depo: {store.name} (kullanılabilir)")
    except credstore.CredentialError as exc:
        store, ids = None, set()
        io.out(f"Depo: kullanılamıyor ({exc.code})")
    managed, env_ids = _managed(env), set(cc.env_credential_ids(env))
    known = ids | {k for k, c in managed.items() if c["credential_required"]}
    env_lower = {x.lower() for x in env_ids}                 # Windows süreç ortamı adları büyük harfe çevirir
    rows = sorted(known | {x for x in env_ids if x.lower() not in {k.lower() for k in known}})
    env_ids = {r for r in rows if r.lower() in env_lower}
    if not rows:
        io.out("Kayıt yok.")
    for cid in rows:
        st = store.info(cid) if store else {"exists": None, "error": "store_unavailable", "updated_at": None,
                                             "valid": False}
        rec = "erişilemez" if st["error"] == "store_unavailable" else "bozuk" if st["exists"] and not st["valid"] \
            else "var" if st["exists"] else "yok"
        cam = managed.get(cid)
        camtxt = "yapılandırmada yok" if cam is None else ("etkin" if cam["enabled"] else "pasif") + \
            (", kimlik bilgisi gerekli" if cam["credential_required"] else ", kimlik bilgisi gerekmez")
        io.out(f"  [{cid}] depo: {rec}" + (f" (güncelleme {st['updated_at']})" if st.get("updated_at") else "")
               + f"  |  kamera: {camtxt}  |  .env düz metin: {'VAR' if cid in env_ids else 'yok'}")
    if env_ids:
        io.out(f"UYARI: .env'de {len(env_ids)} düz metin kimlik bilgisi var"
               + (" (store modunda KULLANILMAZ; temizleme: clean-env-credentials)" if mode == "store" else "") + ".")
    return 0


def remove_credential(cid: str, io: IO | None = None, store=None) -> int:
    io = io or IO()
    if not credstore.CAMERA_ID.match(cid or ""):
        io.out("HATA: geçersiz kamera kimliği.")
        return 2
    store = _store(io, store)
    if store is None:
        return 2
    info = store.info(cid)
    if not info["exists"]:
        io.out(f"'{cid}' için depoda kayıt yok" + (f" ({info['error']})" if info["error"] else "") + ".")
        return 1
    cam = _managed().get(cid)
    if cam and cam["enabled"] and cam["credential_required"]:
        io.out(f"UYARI: '{cid}' ETKİN ve kimlik bilgisi gerektiriyor: silinirse dedektör/kamera yeniden başladığında bu "
               "kamera BAŞLAMAZ (dashboard: Uygulanamadı). Çalışan bağlantı hemen kesilmez.")
    io.out("Bu işlem geri alınamaz: depo yedeklenmez; geri dönmek için parola set-credential ile yeniden girilir.")
    if io.ask("Silmek için kamera kimliğini aynen yazın: ").strip() != cid:
        io.out("İptal edildi; kayıt silinmedi.")
        return 1
    try:
        audit("remove_requested", cid, "pending")
    except OSError:
        io.out("HATA: denetim kaydı yazılamadı; güvenlik için silinmedi.")
        return 2
    try:
        deleted = store.delete(cid)
    except credstore.CredentialError as exc:
        audit("remove", cid, f"failed:{exc.code}")
        io.out(f"HATA: silinemedi ({exc.code}).")
        return 2
    audit("remove", cid, "ok" if deleted else "not_found")
    io.out(f"Silindi: '{cid}'." if deleted else "Kayıt bulunamadı.")
    return 0 if deleted else 1


# ---------------------------------------------------------------- .env geçişi
def _parse(raw):
    user, sep, pw = (raw or "").partition(":")
    if not sep or not user or not pw or any(c in raw for c in "\r\n\x00"):
        return None
    return user, pw


def env_credentials(path: Path) -> dict:
    """{kimlik: ham değer} — yalnız bellekte; çağıran işi bitince bırakır."""
    return {k[len("CAMERA_CRED_"):]: v for k, v in detector_env.read_env_file(path).items()
            if k.upper().startswith("CAMERA_CRED_")}


def inline_sources(path: Path) -> list:
    """VIDEO_SOURCES / SOURCE_n / YOUTUBE_n içinde adrese gömülü kimlik bilgisi taşıyan kaynaklar: yalnız etiket."""
    vals = detector_env.read_env_file(path)
    items = [x.strip() for x in vals.get("VIDEO_SOURCES", "").split(",") if x.strip()]
    items += [v for k, v in sorted(vals.items()) if re.match(r"^(?:YOUTUBE|SOURCE)_\d+$", k) and v.strip()]
    out = []
    for n, it in enumerate(items, 1):
        m = re.match(r"^\[([^\]]*)\]", it)
        url = it.split("=", 1)[1] if "=" in it.split("://", 1)[0] else it
        try:
            netloc = urlsplit(url.split("]", 1)[-1] if url.startswith("[") else url).netloc
        except ValueError:
            continue
        if "@" in netloc:
            out.append(m.group(1) if m else f"kaynak #{n}")
    return out


def env_acl(path: Path) -> str:
    """'restricted' | 'broad' | 'unknown' — dosya yalnız kullanıcı (+SYSTEM, Administrators) tarafından okunabilir mi."""
    try:
        if os.name != "nt":
            return "broad" if path.stat().st_mode & 0o077 else "restricted"
        import subprocess
        r = subprocess.run(["icacls", str(path)], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return "unknown"
        me = _account().lower()
        ok = {me, "nt authority\\system", "builtin\\administrators", f"{getpass.getuser().lower()}"}
        principals = []
        for line in r.stdout.splitlines():
            line = line.replace(str(path), "").strip()
            if ":" in line and not line.lower().startswith("successfully"):
                principals.append(line.split(":(", 1)[0].strip().lower())
        principals = [p for p in principals if p]
        if not principals:
            return "unknown"
        return "restricted" if all(p in ok or p.endswith("\\" + getpass.getuser().lower()) for p in principals) \
            else "broad"
    except (OSError, ValueError):
        return "unknown"


def migration_plan(path: Path, store) -> dict:
    """Gizli değer İÇERMEYEN plan."""
    creds = env_credentials(path)
    entries, parsed = [], {}
    for cid, raw in sorted(creds.items()):
        if not credstore.CAMERA_ID.match(cid):
            entries.append({"camera_id": cid[:40], "action": "invalid", "detail": "camera_id_invalid"})
            continue
        p = _parse(raw)
        if p is None:
            entries.append({"camera_id": cid, "action": "invalid", "detail": "format"})
            continue
        try:
            cur = store.get(cid)
        except credstore.CredentialError as exc:
            entries.append({"camera_id": cid, "action": "store_error", "detail": exc.code})
            continue
        act = "create" if cur is None else "same" if cur == p else "conflict"
        entries.append({"camera_id": cid, "action": act, "detail": None})
        parsed[cid] = p
    managed = _managed()
    have = {e["camera_id"] for e in entries}
    missing = []
    for cid, c in sorted(managed.items()):
        if c["enabled"] and c["credential_required"] and cid not in have:
            try:
                if store.get(cid) is None:
                    missing.append(cid)
            except credstore.CredentialError:
                missing.append(cid)
    count = {a: sum(e["action"] == a for e in entries) for a in ("create", "same", "conflict", "invalid", "store_error")}
    return {"env_file": str(path), "entries": entries, "counts": count, "found": len(creds), "missing": missing,
            "inline_sources": inline_sources(path), "env_acl": env_acl(path), "_parsed": parsed}


def _print_plan(plan: dict, io: IO) -> None:
    c = plan["counts"]
    io.out(f"Kaynak: {plan['env_file']}  (erişim: {plan['env_acl']})")
    io.out(f"Bulunan CAMERA_CRED_* kaydı: {plan['found']}  |  taşınacak: {c['create']}  |  depoda aynı: {c['same']}  |  "
           f"çakışma (depoda farklı): {c['conflict']}  |  hatalı: {c['invalid']}  |  depo hatası: {c['store_error']}")
    for e in plan["entries"]:
        io.out(f"  [{e['camera_id']}] {e['action']}" + (f" ({e['detail']})" if e["detail"] else ""))
    if plan["missing"]:
        io.out(f"Kimlik bilgisi HİÇBİR kaynakta olmayan etkin yönetilen kamera: {', '.join(plan['missing'])}")
    if plan["inline_sources"]:
        io.out(f"UYARI: VIDEO_SOURCES/SOURCE_n içinde adrese gömülü kimlik bilgisi: {', '.join(plan['inline_sources'])} "
               "— bu araç bunları taşımaz; kamerayı dashboard'da aynı kimlikle yönetime alıp set-credential kullanın.")
    if plan["env_acl"] != "restricted":
        io.out(f"UYARI: .env dosya izinleri {plan['env_acl']}: yalnız sizin hesabınız okuyabilmeli.")


def _report(plan: dict, done: list, status: str) -> Path:
    rep = {k: v for k, v in plan.items() if not k.startswith("_")}
    rep.update(at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), status=status, written=done,
               os_user=_account(), env_file_unchanged=True)
    p = _ensure_dir() / f"credential-migration-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.json"
    p.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def migrate(path: Path, apply: bool = False, replace_existing: bool = False, io: IO | None = None, store=None) -> int:
    io = io or IO()
    if not path.exists():
        io.out(f"HATA: {path} yok.")
        return 2
    store = _store(io, store)
    if store is None:
        return 2
    plan = migration_plan(path, store)
    parsed = plan.pop("_parsed")
    try:
        _print_plan(plan, io)
        c = plan["counts"]
        if not apply:
            io.out("KURU ÇALIŞTIRMA: hiçbir şey yazılmadı. Uygulamak için: migrate-credentials --apply")
            return 1 if (c["invalid"] or c["store_error"]) else 0
        if c["store_error"]:
            io.out("HATA: depo hatası olan kayıt var; hiçbir şey yazılmadı.")
            return 2
        if c["invalid"]:
            io.out("HATA: hatalı kayıtlar var (kullanici:parola olmalı); önce .env düzeltilmeli. Hiçbir şey yazılmadı.")
            return 1
        if c["conflict"] and not replace_existing:
            io.out("HATA: depoda FARKLI değerli kayıt var; hangisinin doğru olduğu bilinmeden üzerine yazılmaz "
                   "(bilinçli değiştirme için --replace-existing). Hiçbir şey yazılmadı.")
            return 1
        todo = [e["camera_id"] for e in plan["entries"] if e["action"] in ("create", "conflict")]
        if not todo:
            io.out("Yapılacak işlem yok: tüm kayıtlar depoda aynı (tekrar çalıştırma güvenli).")
            _report(plan, [], "noop")
            return 0
        before = path.read_bytes()
        if io.ask(f"{len(todo)} kayıt güvenli depoya yazılacak (.env DEĞİŞMEZ). Onaylamak için {CONFIRM_MIGRATE} "
                  "yazın: ").strip() != CONFIRM_MIGRATE:
            io.out("İptal edildi; hiçbir şey yazılmadı.")
            return 1
        previous = {cid: store.get(cid) for cid in todo}               # çakışmada eski değer (geri alma için)
        done = []
        try:
            for cid in todo:
                store.put(cid, *parsed[cid])
                done.append(cid)
            bad = [cid for cid, p in parsed.items() if store.get(cid) != p]
            if bad:
                raise credstore.CredentialError("verify_failed", bad[0])
        except credstore.CredentialError as exc:
            for cid in reversed(done):                                  # depoyu eski hâline getir
                try:
                    if previous.get(cid) is not None:
                        store.put(cid, *previous[cid])
                    else:
                        store.delete(cid)
                except credstore.CredentialError:
                    io.out(f"KRİTİK: '{cid}' geri alınamadı; credential-status ile denetleyin.")
            audit("migrate", None, f"rolled_back:{exc.code}", count=len(done))
            io.out(f"HATA: taşıma başarısız ({exc.code}); depoda yapılanlar geri alındı, .env değişmedi.")
            return 2
        finally:
            previous.clear()
        unchanged = path.read_bytes() == before
        before = None
        rp = _report(plan, done, "ok")
        audit("migrate", None, "ok", count=len(done), verified=len(parsed))
        io.out(f"Tamam: {len(done)} kayıt yazıldı, {len(parsed)} kayıt depodan geri okunarak doğrulandı. "
               f".env {'DEĞİŞMEDİ' if unchanged else 'BEKLENMEDİK BİÇİMDE DEĞİŞTİ'}. Rapor (gizli bilgi yok): {rp}")
        io.out("Sonraki adımlar: (1) detector/.env içine CAMERA_CREDENTIAL_SOURCE=store, (2) dedektörü AYNI Windows "
               "hesabıyla yeniden başlatın ve kameraları doğrulayın. Geri dönüş: CAMERA_CREDENTIAL_SOURCE=env (dosya "
               "değişmedi). Düz metin satırları ayrıca ve onayla kaldırılır: clean-env-credentials.")
        return 0
    finally:
        parsed.clear()


# ---------------------------------------------------------------- düz metin temizliği (ayrı, onaylı)
def _replace_preserving_acl(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".ppe-tmp")
    tmp.write_bytes(text.encode("utf-8"))
    try:
        if os.name == "nt":
            import ctypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.ReplaceFileW.argtypes = [ctypes.c_wchar_p] * 3 + [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p]
            if not k.ReplaceFileW(str(path), str(tmp), None, 0, None, None):   # hedefin ACL'i ve öznitelikleri korunur
                raise OSError(ctypes.get_last_error(), "ReplaceFileW")
        else:
            import shutil
            shutil.copymode(path, tmp)
            os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def plaintext_inventory(path: Path, extra_dirs=()) -> list:
    """Düz metin kimlik bilgisi taşıyabilecek DİĞER dosyalar (yalnız adları; içerik okunmaz)."""
    found = [str(p) for p in path.parent.glob(".env*") if p.name not in (path.name, ".env.example") and p.is_file()]
    for d in extra_dirs:
        d = Path(d)
        if d.is_dir():
            found += [str(p) for p in d.rglob("*") if "env" in p.name.lower() and p.name != ".env.example"]
    return sorted(found)


def clean_env(path: Path, apply: bool = False, io: IO | None = None, store=None, inventory_dirs=()) -> int:
    io = io or IO()
    if not path.exists():
        io.out(f"HATA: {path} yok.")
        return 2
    creds = env_credentials(path)
    try:
        if not creds:
            io.out("Dosyada CAMERA_CRED_* yok; yapılacak işlem yok.")
            return 0
        io.out(f"{path} içinde {len(creds)} düz metin kimlik bilgisi: {', '.join(sorted(creds))}")
        inv = plaintext_inventory(path, inventory_dirs)
        if inv:
            io.out("Envanter — düz metin kopya olabilecek diğer dosyalar (bu araç DOKUNMAZ; ayrıca imha/rotasyon "
                   "gerekir):\n  " + "\n  ".join(inv))
        problems = []
        if cc.credential_source(detector_env.read_env_file(path)) != "store":
            problems.append("dosyada CAMERA_CREDENTIAL_SOURCE=store yok (dedektör hâlâ bu satırları kullanıyor)")
        store = store if store is not None else _store(io, None)
        if store is None:
            problems.append("güvenli depo kullanılamıyor")
        else:
            for cid, raw in sorted(creds.items()):
                try:
                    if store.get(cid) != _parse(raw):
                        problems.append(f"'{cid}' depoda yok veya farklı")
                except credstore.CredentialError as exc:
                    problems.append(f"'{cid}' depo hatası ({exc.code})")
        if problems:
            io.out("Temizleme koşulları SAĞLANMADI: " + "; ".join(problems))
            return 1
        io.out("Koşullar sağlandı: her kayıt depoda aynı ve dedektör depo modunda. Kamera erişimini dedektörde "
               "doğruladığınızdan emin olun. Bu parolalar düz metin olarak saklandı: kopyaları yukarıdaki "
               "envanterde/yedeklerde kalabilir — kamera parolalarını değiştirip set-credential ile güncellemeniz "
               "(rotasyon) önerilir.")
        if not apply:
            io.out("KURU ÇALIŞTIRMA: dosya değişmedi. Uygulamak için: clean-env-credentials --apply")
            return 0
        if io.ask(f"{len(creds)} satır kalıcı olarak silinecek (yedek OLUŞTURULMAZ). Onaylamak için {CONFIRM_CLEAN} "
                  "yazın: ").strip() != CONFIRM_CLEAN:
            io.out("İptal edildi; dosya değişmedi.")
            return 1
        raw = path.read_bytes().decode("utf-8")
        keep = []
        for line in raw.splitlines(keepends=True):
            s = line.strip()
            key = s.split("=", 1)[0].strip() if ("=" in s and not s.startswith("#")) else ""
            if not key.upper().startswith("CAMERA_CRED_"):
                keep.append(line)
        new = "".join(keep)
        raw = None
        _replace_preserving_acl(path, new)
        left = env_credentials(path)
        audit("clean_env", None, "ok" if not left else "incomplete", count=len(creds))
        io.out("Tamam: düz metin satırları kaldırıldı; diğer satırlar aynen korundu." if not left else
               "HATA: bazı satırlar kaldırılamadı.")
        return 0 if not left else 2
    finally:
        creds.clear()
