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

FAZ 06-D.1 — VIDEO_SOURCES / SOURCE_n içinde adrese gömülü kimlik bilgisi (rtsp://kullanici:parola@host/...):
  migrate-credentials [--confirm-id K]       kaynaklar dedektörle AYNI ayrıştırıcı ve kimlik kuralıyla çözümlenir;
                                             yalnız kimliği kesin (açık [kimlik] öneki veya operatörün --confirm-id
                                             ile onayladığı türetilmiş kimlik) ve biçimi desteklenen kaynaklar depoya
                                             yazılır; belirsiz/desteklenmeyen olanlar raporlanır, DÖNÜŞTÜRÜLMEZ.
  clean-env-credentials [--camera K]         depoda AYNI kaydı olan kaynağın adresinden kullanıcı bilgisi çıkarılır
                                             (host/port/yol/sorgu bayt bayt korunur), kimlik STORE_CREDENTIAL_CAMERAS'a
                                             eklenir (türetilmiş kimlik [kimlik] önekiyle sabitlenir). Yeni içerik
                                             yazılmadan önce dedektör ayrıştırıcısıyla doğrulanır; yedek oluşturulmaz.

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
from urllib.parse import quote, urlsplit

import camconfig as cc
import camlock
import credstore
import detector_env
import protocol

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
    try:
        declared = set(cc.store_camera_ids(env))              # FAZ 06-D.1: VIDEO_SOURCES kaynakları
    except cc.ConfigError as exc:
        declared = set()
        io.out(f"HATA: {cc.STORE_CAMERAS_KEY} geçersiz ({exc.code}).")
    known = ids | declared | {k for k, c in managed.items() if c["credential_required"]}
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
        camtxt = ("VIDEO_SOURCES (STORE_CREDENTIAL_CAMERAS)" if cid in declared else "yapılandırmada yok") \
            if cam is None else ("etkin" if cam["enabled"] else "pasif") + \
            (", kimlik bilgisi gerekli" if cam["credential_required"] else ", kimlik bilgisi gerekmez")
        io.out(f"  [{cid}] depo: {rec}" + (f" (güncelleme {st['updated_at']})" if st.get("updated_at") else "")
               + f"  |  kamera: {camtxt}  |  .env düz metin: {'VAR' if cid in env_ids else 'yok'}")
    if env_ids:
        io.out(f"UYARI: .env'de {len(env_ids)} düz metin kimlik bilgisi var"
               + (" (store modunda KULLANILMAZ; temizleme: clean-env-credentials)" if mode == "store" else "") + ".")
    embedded = sum(cc.embedded_secret(_item_source(x)) for x in cc.env_source_items(env))
    if embedded:
        io.out(f"UYARI: VIDEO_SOURCES/SOURCE_n içinde {embedded} kaynağın adresinde gömülü kimlik bilgisi var "
               "(analiz ve taşıma: migrate-credentials).")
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


# ---------------------------------------------------------------- FAZ 06-D.1: adrese gömülü kimlik bilgisi
_SOURCE_KEYS = re.compile(r"^(?:VIDEO_SOURCES|(?:YOUTUBE|SOURCE)_\d+|CAMERA_ID_MODE|STORE_CREDENTIAL_CAMERAS)$")
_ORIGIN = {"explicit": "açık kimlik", "index": "SIRADAN türetilmiş kimlik", "source": "adresten türetilmiş kimlik"}
LEGACY_DETAIL = {
    "id_unconfirmed": "kimlik açıkça verilmemiş (sıradan/adresten türetilmiş). Dashboard'da bu kameranın geçmişinin bu "
                      "kimlikte olduğunu doğrulayıp --confirm-id <kimlik> verin (temizlikte kimlik [kimlik] önekiyle "
                      "sabitlenir)",
    "ambiguous_credential": "aynı kimlik için .env'de FARKLI CAMERA_CRED_ değeri var; hangisinin doğru olduğu belirsiz",
    "duplicate_source": "aynı fiziksel kamera birden fazla kimlikle tanımlı; hangi kimliğin doğru olduğu belirsiz",
    "id_conflicts_managed": "aynı kimlik dashboard'da yönetilen kamera (cameras.json) olarak da tanımlı",
    "declared_but_embedded": "STORE_CREDENTIAL_CAMERAS'ta olduğu hâlde adreste hâlâ kimlik bilgisi var",
    "query_secret_unsupported": "sorgu parametresinde token/parola var (depo yalnız kullanıcı:parola tutar)",
    "scheme_unsupported": "rtsp/rtsps dışı adres",
    "userinfo_ambiguous": "adreste birden fazla '@' var (ayrıştırıcılar farklı yorumlar)",
    "username_missing": "kullanıcı adı yok", "password_missing": "parola yok",
    "encoding_invalid": "geçersiz yüzde kodlaması (UTF-8 değil)", "credential_invalid": "kontrol karakteri içeriyor",
    "host_invalid": "geçersiz host", "port_invalid": "geçersiz port", "url_invalid": "adres güvenle çözümlenemedi",
}


def _norm(k: str) -> str:
    return k.upper() if os.name == "nt" else k             # dedektör os.environ'dan okur: Windows'ta adlar büyük harf


def _source_env(text: str) -> dict:
    return {_norm(k): v for k, v in detector_env.parse_env_text(text).items()}


def _item_source(item: str) -> str:
    m = protocol._EXPLICIT_ID.match(item)
    return protocol._split_label((m.group(2) if m else item).strip(), "")[1]


def _overrides() -> list:
    """Süreç ortamında tanımlı kaynak değişkenleri (dedektörde .env'den önce gelir): yalnız adlar."""
    return sorted(k for k in os.environ if _SOURCE_KEYS.match(_norm(k)))


def _dup_keys(text: str) -> list:
    seen, dups = set(), set()
    for line in text.splitlines():
        kv = detector_env.parse_line(line)
        if kv and _SOURCE_KEYS.match(_norm(kv[0])):
            (dups if _norm(kv[0]) in seen else seen).add(_norm(kv[0]))
    return sorted(dups)


def _record_state(store, cid) -> str:
    try:
        i = store.info(cid)
    except credstore.CredentialError as exc:
        return f"store_error:{exc.code}"
    if i.get("error"):
        return f"store_error:{i['error']}"
    return "record_present" if i["exists"] and i["valid"] else "record_corrupt" if i["exists"] else "record_missing"


def legacy_plan(text: str, store, confirm_ids=(), env_creds=None, managed=None) -> dict:
    """VIDEO_SOURCES / SOURCE_n / YOUTUBE_n: dedektörle AYNI ayrıştırıcı (camconfig.env_source_items) ve AYNI kimlik
    kuralı (protocol.camera_entries). Gizli değer içermeyen 'entries' ve 'counts'; yalnız bellekte '_creds'
    {kimlik: (kullanıcı, parola)}, '_clean' {kimlik: kimlik bilgisiz adres}, '_ents', '_shown' (maskeli adres)."""
    env = _source_env(text)
    items = cc.env_source_items(env)
    mode = (env.get("CAMERA_ID_MODE") or "index").strip().lower()
    confirm = set(confirm_ids or ())
    managed = _managed() if managed is None else managed
    res = {"total": len(items), "id_mode": mode, "entries": [], "error": None, "duplicate_ids": [],
           "overrides": _overrides(), "unknown_confirm": [], "_creds": {}, "_clean": {}, "_ents": None, "_shown": {}}
    try:
        store_ids = set(cc.store_camera_ids(env))
    except cc.ConfigError as exc:
        store_ids, res["error"] = set(), exc.code
    try:
        ents, _w = protocol.camera_entries(items, mode)
    except protocol.ProtocolError:                           # yinelenen/geçersiz kimlik: dedektör de başlamaz
        ents = None
        res["error"] = res["error"] or "source_list_invalid"
        ids = [m.group(1).strip() if (m := protocol._EXPLICIT_ID.match(x)) else None for x in items]
        res["duplicate_ids"] = sorted({i for i in ids if i and ids.count(i) > 1})
    if _dup_keys(text):
        res["error"] = res["error"] or "env_key_duplicate"
    if ents is None:
        res["counts"] = _legacy_counts(res, sum(cc.embedded_secret(_item_source(x)) for x in items))
        return res
    res["_ents"] = ents
    dup_src = {c for pair in camlock.duplicate_sources(ents) for c in pair}
    env_lower = {k.lower(): v for k, v in (env_creds or {}).items()}
    implicit_embedded = set()
    for n, (cid, _label, src) in enumerate(ents, 1):
        explicit = bool(protocol._EXPLICIT_ID.match(items[n - 1]))
        e = {"n": n, "camera_id": cid, "id_origin": "explicit" if explicit else mode, "kind": protocol.source_kind(src),
             "embedded": cc.embedded_secret(src), "status": None, "action": None, "detail": None, "encoding": None}
        res["entries"].append(e)
        res["_shown"][n] = protocol.redact_source(src)
        if not e["embedded"]:
            if cid in store_ids:
                e.update(status="store_declared", action=_record_state(store, cid))
            else:
                e["status"] = "no_secret"
            continue
        if not explicit:
            implicit_embedded.add(cid)
        try:
            clean, user, pw = cc.split_embedded(src)
        except cc.ConfigError as exc:
            e.update(status="unsupported", detail=exc.code)
            continue
        raw_ui = urlsplit(src.strip()).netloc.rpartition("@")[0]
        e["encoding"] = "identical" if raw_ui == f"{quote(user, safe='')}:{quote(pw, safe='')}" else "normalized"
        other = env_lower.get(cid.lower())
        detail = ("declared_but_embedded" if cid in store_ids else
                  "id_conflicts_managed" if cid in managed else
                  "duplicate_source" if cid in dup_src else
                  "ambiguous_credential" if other is not None and _parse(other) != (user, pw) else
                  "id_unconfirmed" if not explicit and cid not in confirm else None)
        if detail:
            e.update(status="manual", detail=detail)
            user = pw = raw_ui = None
            continue
        try:
            cur = store.get(cid)
        except credstore.CredentialError as exc:
            e.update(status="store_error", detail=exc.code)
            continue
        e.update(status="ready", action="create" if cur is None else "same" if cur == (user, pw) else "conflict")
        res["_creds"][cid], res["_clean"][cid] = (user, pw), clean
        cur = user = pw = raw_ui = None
    res["unknown_confirm"] = sorted(confirm - implicit_embedded)
    res["counts"] = _legacy_counts(res, sum(e["embedded"] for e in res["entries"]))
    return res


def _legacy_counts(res: dict, embedded: int) -> dict:
    E = res["entries"]
    return {"total": res["total"], "embedded": embedded,
            "in_store": sum(e["action"] in ("same", "conflict", "record_present") for e in E),
            "missing": sum(e["status"] == "store_declared" and e["action"] != "record_present" for e in E),
            "duplicate_ids": len(res["duplicate_ids"]),
            "ambiguous": sum(e["status"] == "manual" for e in E),
            "unsupported": sum(e["status"] == "unsupported" for e in E),
            "ready": sum(e["status"] == "ready" for e in E),
            "manual": sum(e["status"] in ("manual", "unsupported", "store_error") for e in E)}


def _public(lg: dict) -> dict:
    return {k: v for k, v in lg.items() if not k.startswith("_")}


def _entry_text(e: dict, shown: dict) -> str:
    st, act = e["status"], e["action"]
    if st == "ready":
        txt = {"create": "HAZIR: depoya yazılacak", "same": "HAZIR: depoda AYNI kayıt var (adres temizlenebilir)",
               "conflict": "ÇAKIŞMA: depoda FARKLI kayıt var"}[act]
        if e["encoding"] == "normalized":
            txt += " (yüzde kodlaması normalize edilir; kameraya giden bilgi aynıdır)"
    elif st == "store_declared":
        txt = {"record_present": "depodan okunuyor (STORE_CREDENTIAL_CAMERAS), kayıt var",
               "record_missing": "STORE_CREDENTIAL_CAMERAS'ta ama depoda KAYIT YOK -> kamera başlamaz",
               "record_corrupt": "STORE_CREDENTIAL_CAMERAS'ta ama kayıt BOZUK -> kamera başlamaz"}.get(
            act, f"STORE_CREDENTIAL_CAMERAS'ta; depo erişilemez ({act})")
    elif st == "store_error":
        txt = f"depo hatası ({e['detail']})"
    else:
        txt = ("ELLE MÜDAHALE: " if st == "manual" else "DESTEKLENMİYOR (dönüştürülmez): ") + \
            LEGACY_DETAIL.get(e["detail"], e["detail"])
    return f"  #{e['n']} [{e['camera_id']}] ({_ORIGIN.get(e['id_origin'], e['id_origin'])})  {shown.get(e['n'], '')}" \
           f"  ->  {txt}"


def _print_legacy(lg: dict, io) -> None:
    c = lg["counts"]
    io.out(f"VIDEO_SOURCES/SOURCE_n/YOUTUBE_n: toplam kamera {c['total']}  |  adrese gömülü kimlik bilgisi: "
           f"{c['embedded']}  |  depoda karşılığı olan: {c['in_store']}  |  depoda eksik: {c['missing']}  |  yinelenen "
           f"kimlik: {c['duplicate_ids']}  |  belirsiz eşleşme: {c['ambiguous']}  |  desteklenmeyen biçim: "
           f"{c['unsupported']}  |  taşınmaya hazır: {c['ready']}  |  elle müdahale: {c['manual']}")
    if lg["error"]:
        io.out(f"HATA: kaynak listesi güvenle çözümlenemedi ({lg['error']}"
               + (f": {', '.join(lg['duplicate_ids'])}" if lg["duplicate_ids"] else "")
               + "); adrese gömülü kimlik bilgileri DÖNÜŞTÜRÜLMEZ (dedektör de bu listeyle başlamaz).")
    for e in lg["entries"]:
        if e["status"] != "no_secret":
            io.out(_entry_text(e, lg["_shown"]))
    if lg["overrides"]:
        io.out(f"UYARI: süreç ortamında {', '.join(lg['overrides'])} tanımlı: dedektör .env yerine bunları kullanır; "
               "analiz yalnız dosyayı kapsar.")
    if lg["unknown_confirm"]:
        io.out(f"HATA: --confirm-id {', '.join(lg['unknown_confirm'])}: kimliği türetilmiş ve adresinde kimlik bilgisi "
               "olan bir kaynakla eşleşmiyor (yazım hatası?).")


def migration_plan(path: Path, store, confirm_ids=()) -> dict:
    """Gizli değer İÇERMEYEN plan: CAMERA_CRED_* kayıtları + (FAZ 06-D.1) adrese gömülü kimlik bilgileri."""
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
    legacy = legacy_plan(path.read_bytes().decode("utf-8"), store, confirm_ids, creds, managed)
    creds.clear()
    amb = {e["camera_id"].lower() for e in legacy["entries"] if e["detail"] == "ambiguous_credential"}
    for e in entries:                                        # aynı kimliğe iki farklı değer: hiçbiri taşınmaz
        if e["camera_id"].lower() in amb:
            e.update(action="invalid", detail="ambiguous_with_source")
            parsed.pop(e["camera_id"], None)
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
    return {"env_file": str(path), "entries": entries, "counts": count, "found": len(have), "missing": missing,
            "legacy": _public(legacy), "env_acl": env_acl(path), "_parsed": parsed, "_legacy": legacy}


def _print_plan(plan: dict, io: IO, legacy: dict) -> None:
    c = plan["counts"]
    io.out(f"Kaynak: {plan['env_file']}  (erişim: {plan['env_acl']})")
    io.out(f"Bulunan CAMERA_CRED_* kaydı: {plan['found']}  |  taşınacak: {c['create']}  |  depoda aynı: {c['same']}  |  "
           f"çakışma (depoda farklı): {c['conflict']}  |  hatalı: {c['invalid']}  |  depo hatası: {c['store_error']}")
    for e in plan["entries"]:
        io.out(f"  [{e['camera_id']}] {e['action']}" + (f" ({e['detail']})" if e["detail"] else ""))
    if plan["missing"]:
        io.out(f"Kimlik bilgisi HİÇBİR kaynakta olmayan etkin yönetilen kamera: {', '.join(plan['missing'])}")
    _print_legacy(legacy, io)
    if plan["env_acl"] != "restricted":
        io.out(f"UYARI: .env dosya izinleri {plan['env_acl']}: yalnız sizin hesabınız okuyabilmeli.")


def _report(plan: dict, done: list, status: str) -> Path:
    rep = {k: v for k, v in plan.items() if not k.startswith("_")}
    rep.update(at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), status=status, written=done,
               os_user=_account(), env_file_unchanged=True)
    p = _ensure_dir() / f"credential-migration-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.json"
    p.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def migrate(path: Path, apply: bool = False, replace_existing: bool = False, io: IO | None = None, store=None,
            confirm_ids=()) -> int:
    io = io or IO()
    if not path.exists():
        io.out(f"HATA: {path} yok.")
        return 2
    store = _store(io, store)
    if store is None:
        return 2
    plan = migration_plan(path, store, confirm_ids)
    parsed, lg = plan.pop("_parsed"), plan.pop("_legacy")
    try:
        _print_plan(plan, io, lg)
        c, lc = plan["counts"], lg["counts"]
        ready = [e for e in lg["entries"] if e["status"] == "ready"]
        if not apply:
            io.out("KURU ÇALIŞTIRMA: hiçbir dosya veya depo kaydı değiştirilmedi. Uygulamak için: migrate-credentials "
                   "--apply")
            return 1 if (c["invalid"] or c["store_error"] or lc["manual"] or lg["error"] or lg["unknown_confirm"]) \
                else 0
        if c["store_error"] or any(e["status"] == "store_error" for e in lg["entries"]):
            io.out("HATA: depo hatası olan kayıt var; hiçbir şey yazılmadı.")
            return 2
        if c["invalid"]:
            io.out("HATA: hatalı/belirsiz CAMERA_CRED_* kayıtları var (kullanici:parola olmalı; aynı kimliğe adreste "
                   "farklı değer olmamalı); önce .env düzeltilmeli. Hiçbir şey yazılmadı.")
            return 1
        if lg["error"] or lg["unknown_confirm"]:
            io.out("HATA: kaynak listesi/kimlik onayı sorunlu (yukarıda); hiçbir şey yazılmadı.")
            return 1
        conflicts = c["conflict"] + sum(e["action"] == "conflict" for e in ready)
        if conflicts and not replace_existing:
            io.out("HATA: depoda FARKLI değerli kayıt var; hangisinin doğru olduğu bilinmeden üzerine yazılmaz "
                   "(bilinçli değiştirme için --replace-existing). Hiçbir şey yazılmadı.")
            return 1
        verify = {**parsed, **lg["_creds"]}                  # çakışmada ikisi aynıdır (farklıysa yukarıda durdu)
        writes = {e["camera_id"]: parsed[e["camera_id"]] for e in plan["entries"] if e["action"] in ("create", "conflict")}
        writes.update({e["camera_id"]: lg["_creds"][e["camera_id"]] for e in ready if e["action"] in ("create", "conflict")})
        todo = sorted(writes)
        if not todo:
            io.out("Yapılacak işlem yok: taşınabilir tüm kayıtlar depoda aynı (tekrar çalıştırma güvenli).")
            _report(plan, [], "noop")
            _next_steps_legacy(lg, io)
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
                store.put(cid, *writes[cid])
                done.append(cid)
            bad = [cid for cid, p in verify.items() if store.get(cid) != p]
            if bad:
                raise credstore.CredentialError("verify_failed", bad[0])
        except credstore.CredentialError as exc:
            for cid in reversed(done):                                  # yalnız BU işlemin yazdıkları geri alınır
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
            writes.clear()
        unchanged = path.read_bytes() == before
        before = None
        rp = _report(plan, done, "ok")
        audit("migrate", None, "ok", count=len(done), verified=len(verify), sources=sum(e["camera_id"] in done
                                                                                          for e in ready))
        io.out(f"Tamam: {len(done)} kayıt yazıldı, {len(verify)} kayıt depodan geri okunarak doğrulandı. "
               f".env {'DEĞİŞMEDİ' if unchanged else 'BEKLENMEDİK BİÇİMDE DEĞİŞTİ'}. Rapor (gizli bilgi yok): {rp}")
        if plan["entries"]:
            io.out("CAMERA_CRED_* için sonraki adımlar: (1) detector/.env içine CAMERA_CREDENTIAL_SOURCE=store, (2) "
                   "dedektörü AYNI Windows hesabıyla yeniden başlatın ve kameraları doğrulayın. Geri dönüş: "
                   "CAMERA_CREDENTIAL_SOURCE=env (dosya değişmedi). Düz metin satırları ayrıca ve onayla kaldırılır: "
                   "clean-env-credentials.")
        _next_steps_legacy(lg, io)
        return 0
    finally:
        parsed.clear()
        lg["_creds"].clear()


def _next_steps_legacy(lg: dict, io: IO) -> None:
    if any(e["status"] == "ready" for e in lg["entries"]):
        io.out("Adrese gömülü kaynaklar: dedektör bu adresleri (içindeki bilgiyle) KULLANMAYA DEVAM EDER; depo henüz "
               "kullanılmıyor. Depoya geçirmek için (CAMERA_CREDENTIAL_SOURCE=store tanımlıyken): python camconfig.py "
               "clean-env-credentials --camera <kimlik>  (kamera kamera önerilir: adres temizlenir, kimlik "
               "STORE_CREDENTIAL_CAMERAS'a eklenir; dedektör yeniden başlatılıp kamera doğrulanır).")
    if any(e["status"] in ("manual", "unsupported") for e in lg["entries"]):
        io.out("Elle müdahale bekleyen kaynaklar TAŞINMADI (yukarıdaki nedenler). Güvenli yol: kimliği doğrulayıp "
               "--confirm-id ile yeniden çalıştırmak ya da kaynağı dashboard'da aynı kimlikle yönetime alıp "
               "set-credential kullanmak.")


# ---------------------------------------------------------------- düz metin temizliği (ayrı, onaylı)
def _os_replace_file(dst: Path, src: Path) -> None:
    """ReplaceFileW: hedefin ACL'i ve öznitelikleri korunur. Hata -> OSError(winerror)."""
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.ReplaceFileW.argtypes = [ctypes.c_wchar_p] * 3 + [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p]
    if not k.ReplaceFileW(str(dst), str(src), None, 0, None, None):
        raise OSError(ctypes.get_last_error(), "ReplaceFileW")


REPLACE_TRANSIENT = {5, 32, 33, 1175}                        # erişim reddi, paylaşım/kilit ihlali, hedef kaldırılamadı
REPLACE_ATTEMPTS = 6


def _replace_preserving_acl(path: Path, text: str) -> str:
    """Döner: 'acl_preserved' | 'acl_inherited'. OSError yalnız hedef dosya ESKİ hâliyle yerindeyken yükselir.
    Yedek dosya adı VERİLMEZ (düz metin kopya oluşmaz). ReplaceFileW, hedefi silip yeni dosyayı taşıyamadan
    başarısız olursa (ERROR_UNABLE_TO_MOVE_REPLACEMENT) doğrulanmış yeni içerik yerine konur: dosya kaybolmaz.
    Geçici hatalar (dosyayı kısa süre açık tutan tarayıcı/indeksleyici: paylaşım/kilit ihlali, erişim reddi,
    ERROR_UNABLE_TO_REMOVE_REPLACED) kısa beklemeyle yeniden denenir; her denemede hedef eski hâliyle yerindedir."""
    tmp = path.with_name(path.name + ".ppe-tmp")
    tmp.write_bytes(text.encode("utf-8"))
    try:
        if os.name == "nt":
            for attempt in range(REPLACE_ATTEMPTS):
                try:
                    _os_replace_file(path, tmp)
                    break
                except OSError as exc:
                    if not path.exists() and tmp.exists():
                        os.replace(tmp, path)
                        return "acl_inherited"
                    if exc.errno not in REPLACE_TRANSIENT or attempt == REPLACE_ATTEMPTS - 1:
                        raise
                    time.sleep(0.2 * (attempt + 1))
        else:
            import shutil
            shutil.copymode(path, tmp)
            os.replace(tmp, path)
        return "acl_preserved"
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


def _set_value(line: str, value: str) -> str:
    """'ANAHTAR = "değer"  ' satırında yalnız değeri değiştirir (boşluk, tırnak ve satır sonu korunur)."""
    body = line.rstrip("\r\n")
    eol = line[len(body):]
    key, rest = body.split("=", 1)
    lead, trail = rest[:len(rest) - len(rest.lstrip())], rest[len(rest.rstrip()):]
    v = rest.strip()
    q = v[0] if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'" else ""
    return f"{key}={lead}{q}{value}{q}{trail}{eol}"


def _sanitized_text(text: str, lg: dict, conv: list, remove_creds: bool) -> str:
    """Yeni dosya içeriği: dönüştürülen kaynakların adresinden kullanıcı bilgisi çıkarılır (gerekirse kimlik
    [kimlik]Etiket= önekiyle sabitlenir), kimlikler STORE_CREDENTIAL_CAMERAS'a eklenir, istenirse CAMERA_CRED_*
    satırları kaldırılır. Diğer satırlar bayt bayt aynıdır. Sonuç _verify_sanitized ile ayrıca doğrulanır."""
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    env = _source_env(text)
    items, ents = cc.env_source_items(env), lg["_ents"]
    new_items = {}
    for e in conv:
        n = e["n"]
        cid, label, src = ents[n - 1]
        clean, item = lg["_clean"][cid], items[n - 1]
        if e["id_origin"] == "explicit":
            if not item.endswith(src):
                raise cc.ConfigError("verify_failed", cid)
            new_items[n] = item[:len(item) - len(src)] + clean
        else:                                                # kimlik ve etiket aynen sabitlenir
            new_items[n] = f"[{cid}]{label}={clean}"
    out, vs_idx, numbered, st_idx = list(lines), None, [], None
    for i, line in enumerate(lines):
        kv = detector_env.parse_line(line)
        if not kv:
            continue
        k = _norm(kv[0])
        if k == "VIDEO_SOURCES":
            vs_idx = i
        elif k == cc.STORE_CAMERAS_KEY:
            st_idx = i
        elif (m := cc.SOURCE_KEY.match(k)) and kv[1].strip():
            numbered.append((int(m.group(1)), kv[1].strip(), i))
    pos = 0
    if vs_idx is not None:
        pieces = detector_env.parse_line(lines[vs_idx])[1].split(",")
        changed = False
        for j, piece in enumerate(pieces):
            if not piece.strip():
                continue
            pos += 1
            if pos in new_items:
                lead, trail = piece[:len(piece) - len(piece.lstrip())], piece[len(piece.rstrip()):]
                pieces[j], changed = lead + new_items[pos] + trail, True
        if changed:
            out[vs_idx] = _set_value(lines[vs_idx], ",".join(pieces))
    for _num, _v, i in sorted(numbered):
        pos += 1
        if pos in new_items:
            out[i] = _set_value(lines[i], new_items[pos])
    if pos != len(items):
        raise cc.ConfigError("verify_failed")
    add = [e["camera_id"] for e in conv]
    if add:
        if st_idx is not None:
            cur = [x.strip() for x in detector_env.parse_line(lines[st_idx])[1].split(",") if x.strip()]
            out[st_idx] = _set_value(lines[st_idx], ",".join(cur + [a for a in add if a not in cur]))
        else:
            if out and not out[-1].endswith(("\n", "\r")):
                out[-1] += eol
            out.append(f"# FAZ 06-D.1: bu kameraların kimlik bilgisi güvenli depoda (python camconfig.py "
                       f"credential-status){eol}")
            out.append(f"{cc.STORE_CAMERAS_KEY}={','.join(add)}{eol}")
    if remove_creds:
        out = [ln for ln in out if not ((kv := detector_env.parse_line(ln)) and kv[0].upper().startswith("CAMERA_CRED_"))]
    new_items.clear()
    return "".join(out)


def _verify_sanitized(old: str, new: str, lg: dict, conv: list, remove_creds: bool, store) -> None:
    """Yazmadan ÖNCE: (1) kaynak listesi aynı kimlik, etiket ve sırayla çözümlenir; yalnız dönüştürülen adresler
    değişmiştir, (2) diğer tüm değişkenler aynıdır, (3) dedektör açılış doğrulaması (legacy_store_cameras: store modu,
    kayıt var, adres kimlik bilgisiz) geçer, (4) depodaki kayıt adresteki bilgiyle hâlâ aynıdır. Aksi -> ConfigError."""
    old_env, new_env = _source_env(old), _source_env(new)
    try:
        new_ents, _w = protocol.camera_entries(cc.env_source_items(new_env), lg["id_mode"])
    except protocol.ProtocolError:
        raise cc.ConfigError("verify_failed") from None
    ids = {e["camera_id"] for e in conv}
    expected = [(cid, label, lg["_clean"][cid] if cid in ids else src) for cid, label, src in lg["_ents"]]
    if new_ents != expected:
        raise cc.ConfigError("verify_failed")

    def rest(env):
        return {k: v for k, v in env.items() if not (_SOURCE_KEYS.match(k) or (remove_creds and
                                                                                k.upper().startswith("CAMERA_CRED_")))}
    if rest(old_env) != rest(new_env) or old_env.get("CAMERA_ID_MODE") != new_env.get("CAMERA_ID_MODE"):
        raise cc.ConfigError("verify_failed")
    if remove_creds and any(k.upper().startswith("CAMERA_CRED_") for k in new_env):
        raise cc.ConfigError("verify_failed")
    if any(cc.embedded_secret(src) for cid, _l, src in new_ents if cid in ids):
        raise cc.ConfigError("verify_failed")
    if not ids <= set(cc.legacy_store_cameras(new_ents, new_env, store)):
        raise cc.ConfigError("verify_failed")
    for cid in ids:
        try:
            if store.get(cid) != lg["_creds"][cid]:
                raise cc.ConfigError("record_changed", cid)
        except credstore.CredentialError as exc:
            raise cc.ConfigError(exc.code, cid) from None


def _keep_reason(e: dict, cameras) -> str:
    if e["status"] == "ready":
        if cameras and e["camera_id"] not in cameras:
            return "--camera ile seçilmedi"
        return "depoda kayıt YOK veya FARKLI: önce migrate-credentials --apply"
    if e["status"] == "store_error":
        return f"depo hatası ({e['detail']})"
    return LEGACY_DETAIL.get(e["detail"], e["detail"] or "")


def clean_env(path: Path, apply: bool = False, io: IO | None = None, store=None, inventory_dirs=(), confirm_ids=(),
              cameras=()) -> int:
    """AYRI ve onaylı temizlik: (a) CAMERA_CRED_* satırları (yalnız tümü depoda AYNI ise ve --camera verilmemişse),
    (b) FAZ 06-D.1: adrese gömülü kimlik bilgisi — yalnız depoda AYNI kaydı olan, kimliği kesin (açık veya
    --confirm-id) ve biçimi desteklenen kaynaklar; adres temizlenir, kimlik STORE_CREDENTIAL_CAMERAS'a eklenir.
    Koşul: dosyada CAMERA_CREDENTIAL_SOURCE=store. Yeni içerik yazmadan önce doğrulanır; yedek oluşturulmaz."""
    io = io or IO()
    if not path.exists():
        io.out(f"HATA: {path} yok.")
        return 2
    text = path.read_bytes().decode("utf-8")
    creds = env_credentials(path)
    cameras = set(cameras or ())
    embedded = sum(cc.embedded_secret(_item_source(x)) for x in cc.env_source_items(_source_env(text)))
    lg, new = None, None
    try:
        if not creds and not embedded:
            io.out("Dosyada CAMERA_CRED_* veya adrese gömülü kimlik bilgisi yok; yapılacak işlem yok.")
            return 0
        if creds:
            io.out(f"{path} içinde {len(creds)} düz metin kimlik bilgisi: {', '.join(sorted(creds))}")
        if embedded:
            io.out(f"{path} içinde adrese gömülü kimlik bilgisi taşıyan kaynak: {embedded}")
        inv = plaintext_inventory(path, inventory_dirs)
        if inv:
            io.out("Envanter — düz metin kopya olabilecek diğer dosyalar (bu araç DOKUNMAZ; ayrıca imha/rotasyon "
                   "gerekir):\n  " + "\n  ".join(inv))
        problems = []
        if cc.credential_source(detector_env.read_env_file(path)) != "store":
            problems.append("dosyada CAMERA_CREDENTIAL_SOURCE=store yok (dedektör hâlâ bu bilgileri kullanıyor)")
        store = store if store is not None else _store(io, None)
        if store is None:
            problems.append("güvenli depo kullanılamıyor")
        else:
            if creds and not cameras:
                for cid, raw in sorted(creds.items()):
                    try:
                        if store.get(cid) != _parse(raw):
                            problems.append(f"'{cid}' depoda yok veya farklı")
                    except credstore.CredentialError as exc:
                        problems.append(f"'{cid}' depo hatası ({exc.code})")
            lg = legacy_plan(text, store, confirm_ids, creds)
            if embedded or lg["counts"]["missing"]:
                _print_legacy(lg, io)
            if lg["error"]:
                problems.append(f"kaynak listesi güvenle çözümlenemedi ({lg['error']})")
            if lg["overrides"]:
                problems.append(f"süreç ortamında {', '.join(lg['overrides'])} tanımlı (dosyadan farklı liste)")
            if lg["unknown_confirm"]:
                problems.append(f"--confirm-id eşleşmedi: {', '.join(lg['unknown_confirm'])}")
            unknown = cameras - {e["camera_id"] for e in lg["entries"] if e["embedded"]}
            if unknown:
                problems.append(f"--camera ile verilen kimlik adresinde kimlik bilgisi olan bir kaynak değil: "
                                f"{', '.join(sorted(unknown))}")
        if problems:
            io.out("Temizleme koşulları SAĞLANMADI: " + "; ".join(problems) + ". Dosya DEĞİŞMEDİ.")
            return 1
        conv = [e for e in lg["entries"] if e["status"] == "ready" and e["action"] == "same"
                and (not cameras or e["camera_id"] in cameras)]
        keep = [e for e in lg["entries"] if e["embedded"] and e not in conv]
        for e in keep:
            io.out(f"  #{e['n']} [{e['camera_id']}] DEĞİŞMEYECEK: {_keep_reason(e, cameras)}")
        remove_creds = bool(creds) and not cameras
        if not conv and not remove_creds:
            io.out("Temizlenebilecek kaynak yok; dosya DEĞİŞMEDİ.")
            return 1
        new = _sanitized_text(text, lg, conv, remove_creds)
        _verify_sanitized(text, new, lg, conv, remove_creds, store)
        if conv:
            io.out(f"{len(conv)} kaynağın adresinden kimlik bilgisi kaldırılacak ve STORE_CREDENTIAL_CAMERAS'a "
                   f"eklenecek: {', '.join(e['camera_id'] for e in conv)} (host, port, yol ve sorgu aynen korunur; "
                   "kamera kimliği ve etiketi değişmez — doğrulandı).")
            pinned = [e["camera_id"] for e in conv if e["id_origin"] != "explicit"]
            if pinned:
                io.out(f"Kimliği türetilmiş kaynaklar [kimlik] önekiyle SABİTLENECEK: {', '.join(pinned)}")
        if remove_creds:
            io.out(f"{len(creds)} CAMERA_CRED_* satırı kaldırılacak.")
        io.out("Diğer tüm satırlar bayt bayt korunur; yedek OLUŞTURULMAZ. Bu parolalar düz metin olarak saklandı: "
               "kopyaları envanterde/yedeklerde kalabilir — kamera parolalarını değiştirip set-credential ile "
               "güncellemeniz (rotasyon) önerilir. Uygulandıktan sonra dedektörü AYNI Windows hesabıyla yeniden "
               "başlatıp kamerayı doğrulayın.")
        if not apply:
            io.out("KURU ÇALIŞTIRMA: dosya değişmedi. Uygulamak için: clean-env-credentials --apply")
            return 0
        if io.ask(f"Dosya kalıcı olarak değiştirilecek (yedek OLUŞTURULMAZ). Onaylamak için {CONFIRM_CLEAN} "
                  "yazın: ").strip() != CONFIRM_CLEAN:
            io.out("İptal edildi; dosya değişmedi.")
            return 1
        try:
            how = _replace_preserving_acl(path, new)
        except OSError as exc:
            audit("clean_env", None, f"failed:{exc.errno}")
            io.out(f"HATA: dosya güncellenemedi (Windows hata {exc.errno}; dosya başka bir süreçte açık olabilir); "
                   "dosya DEĞİŞMEDİ (eski hâliyle yerinde). Bir süre sonra yeniden deneyin.")
            return 2
        ok = path.read_bytes() == new.encode("utf-8")
        audit("clean_env", None, "ok" if ok else "verify_failed", count=len(creds) if remove_creds else 0,
              sources=len(conv), cameras=[e["camera_id"] for e in conv], acl=how)
        if how != "acl_preserved":
            io.out("UYARI: dosya izinleri korunamadı (klasörden miras alındı); icacls ile denetleyin.")
        io.out("Tamam: dosya güncellendi ve geri okunarak doğrulandı; diğer satırlar aynen korundu." if ok else
               "HATA: yazılan dosya beklenenle aynı değil; credential-status ve dosyayı denetleyin.")
        return 0 if ok else 2
    except cc.ConfigError as exc:
        io.out(f"HATA: güvenli dönüştürme doğrulanamadı ({exc.code}"
               + (f", kamera {exc.camera_id}" if exc.camera_id else "") + "); dosya DEĞİŞMEDİ.")
        return 2
    finally:
        creds.clear()
        if lg:
            lg["_creds"].clear()
        text = new = None
