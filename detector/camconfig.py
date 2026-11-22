"""FAZ 06-C: dashboard'da yönetilen kamera yapılandırmasının dedektör bilgisayarına uygulanması (operatör prosedürü).

    python camconfig.py sync [--dry-run]   # dashboard'dan istenen yapılandırmayı çek, doğrula, cameras.json yaz
    python camconfig.py status             # bu bilgisayardaki dosya ile dashboard'daki istenen sürümleri karşılaştır
    python camconfig.py rollback           # bir önceki cameras.json'a dön

Akış (canlı yeniden yükleme YOK — dedektör kaynak listesini yalnız açılışta okur):
  1. Yönetici dashboard'da kamerayı ekler/düzenler/pasifleştirir -> istenen yapılandırma (config_version) PENDING.
  2. Operatör dedektör bilgisayarında `camconfig.py sync` çalıştırır: yapılandırma INGEST_TOKEN ile
     GET /ingest/cameras/config'ten alınır, sıkı doğrulanır, kimlik bilgisi kontrol edilir, cameras.json ATOMİK yazılır
     (önceki .bak olarak kalır) ve sonuç POST /ingest/cameras/report ile dashboard'a bildirilir (staged / failed).
     Herhangi bir etkin kamerada sorun varsa DOSYA YAZILMAZ (hep ya da hiç); çalışan yapılandırma değişmez.
  3. Operatör dedektörü yeniden başlatır (`supervisor.py stop` + `supervisor.py run`). Dedektör her karede uyguladığı
     config_version'ı bildirir; dashboard istenenle aynıysa APPLIED gösterir.

FAZ 06-D.1: VIDEO_SOURCES/SOURCE_n kaynakları için (store modunda) STORE_CREDENTIAL_CAMERAS=kimlik,... — bu kameraların
adresi kimlik bilgisizdir; kayıt açılışta doğrulanır ve kamera süreci kendi kaydını okur (legacy_store_cameras,
worker_source; geçiş: credops.migrate / clean_env).

Kimlik bilgisi dashboard'a ve cameras.json'a HİÇ yazılmaz: detector/.env (mevcut gizli bilgi dosyası) içinde
`CAMERA_CRED_<kamera_kimliği>=kullanici:parola`. Hiçbir çıktıya kimlik bilgisi veya tam adres yazılmaz.

Dedektör yalnız `CAMERA_CONFIG_FILE` tanımlıysa (detector/.env; ör. CAMERA_CONFIG_FILE=cameras.json) bu dosyayı okur;
tanımlı değilse davranış değişmez. Dosyadaki kameralar mevcut VIDEO_SOURCES/YOUTUBE_n kaynaklarına EKLENİR (yönetilmeyen
kaynaklar çalışmaya devam eder); bu durumda videos/ klasörü yedeği kullanılmaz. Dosya eksik/bozuk veya bir etkin
kameranın kimlik bilgisi yoksa dedektör kod 2 (config_invalid, fatal) ile çıkar: supervisor yeniden başlatma döngüsüne
girmez, sessizce eski kaynaklara da dönülmez."""
import argparse
import ipaddress
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote_to_bytes, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import detector_env  # noqa: E402

SCHEMA = "ppe.camera-config/1"
REPORT_SCHEMA = "ppe.camera-config-report/1"
SCHEMES = ("rtsp", "rtsps")
CAMERA_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
NAME_BAD = re.compile(r"[=\[\]\x00-\x1f\x7f]")
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
PATH_RE = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:%/?-]{0,511}$")
SENSITIVE_KEYS = {"password", "passwd", "pass", "pwd", "user", "username", "login", "token", "access_token", "auth",
                  "authorization", "key", "apikey", "api_key", "secret", "signature", "sig", "credential",
                  "credentials", "session", "sessionid"}           # protocol.SENSITIVE_KEYS ile aynı (test eder)
MAX_CAMERAS = 256
MAX_BYTES = 1024 * 1024
VERSIONS_ENV = "PPE_CAMERA_CONFIG_VERSIONS"


class ConfigError(ValueError):
    """code: sabit sözlük (rapor/loga yalnız bu gider); camera_id: ilgili kamera (varsa)."""

    def __init__(self, code: str, camera_id: str | None = None, detail: str = ""):
        super().__init__(f"{code}" + (f" [{camera_id}]" if camera_id else "") + (f": {detail}" if detail else ""))
        self.code, self.camera_id = code, camera_id


# ---------------------------------------------------------------- doğrulama
def valid_host(h) -> bool:
    if not isinstance(h, str) or not h:
        return False
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return bool(HOST_RE.match(h))


def validate_camera(c) -> dict:
    if not isinstance(c, dict):
        raise ConfigError("camera_not_object")
    cid = c.get("camera_id")
    if not isinstance(cid, str) or not CAMERA_ID.match(cid):
        raise ConfigError("camera_id_invalid")
    name = c.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 120 or NAME_BAD.search(name):
        raise ConfigError("name_invalid", cid)
    if c.get("scheme") not in SCHEMES:
        raise ConfigError("scheme_invalid", cid)
    if not valid_host(c.get("host")):
        raise ConfigError("host_invalid", cid)
    port = c.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError("port_invalid", cid)
    path = c.get("path")
    if not isinstance(path, str) or not PATH_RE.match(path) or "@" in path:
        raise ConfigError("path_invalid", cid)
    if "?" in path and any(k.lower() in SENSITIVE_KEYS for k, _ in parse_qsl(path.split("?", 1)[1])):
        raise ConfigError("path_has_secret", cid)
    for k in ("enabled", "credential_required"):
        if not isinstance(c.get(k), bool):
            raise ConfigError(f"{k}_invalid", cid)
    ver = c.get("config_version")
    if isinstance(ver, bool) or not isinstance(ver, int) or not 1 <= ver <= 2**31 - 1:
        raise ConfigError("version_invalid", cid)
    return {"camera_id": cid, "name": name.strip(), "scheme": c["scheme"], "host": c["host"], "port": port,
            "path": path, "enabled": c["enabled"], "credential_required": c["credential_required"],
            "config_version": ver}


def validate_doc(doc) -> list:
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise ConfigError("schema_invalid")
    cams = doc.get("cameras")
    if not isinstance(cams, list) or len(cams) > MAX_CAMERAS:
        raise ConfigError("cameras_invalid")
    out, seen = [], set()
    for c in cams:
        v = validate_camera(c)
        if v["camera_id"] in seen:
            raise ConfigError("camera_id_duplicate", v["camera_id"])
        seen.add(v["camera_id"])
        out.append(v)
    return out


# ---------------------------------------------------------------- kimlik bilgisi ve adres
def _env() -> dict:
    """Süreç ortamı önceliklidir (detector._load_env ile aynı kural), sonra detector/.env."""
    return {**detector_env.read_env_file(), **os.environ}


CRED_SOURCES = ("env", "store")
STORE_ENV = "PPE_CAMERA_STORE_CREDENTIALS"


def credential_source(env: dict | None = None) -> str:
    """FAZ 06-D: CAMERA_CREDENTIAL_SOURCE = env (06-C: detector/.env CAMERA_CRED_<kimlik>, düz metin; varsayılan,
    geriye uyumluluk) | store (Windows Credential Manager; YALNIZ depo — eksik kayıtta .env'e DÜŞÜLMEZ)."""
    v = ((env if env is not None else _env()).get("CAMERA_CREDENTIAL_SOURCE") or "env").strip().lower()
    if v not in CRED_SOURCES:
        raise ConfigError("credential_source_invalid")
    return v


def store_credential(camera_id: str, store=None):
    """Güvenli depodan (kullanıcı, parola) veya None. Depo hatası ConfigError'a çevrilir (kod; içerik yok)."""
    import credstore
    try:
        return (store or credstore.open_store()).get(camera_id)
    except credstore.CredentialError as exc:
        raise ConfigError(exc.code if exc.code.startswith(("store_", "credential_")) else "credential_unavailable",
                          camera_id) from None


def env_credential_ids(env: dict | None = None) -> list:
    """Ortamda/.env'de CAMERA_CRED_* adları (yalnız kimlikler; değer okunmaz). Windows büyük harf kopyaları dahil."""
    env = env if env is not None else _env()
    return sorted({k[len("CAMERA_CRED_"):] for k in env if k.upper().startswith("CAMERA_CRED_")})


def credential(camera_id: str, env: dict | None = None):
    """CAMERA_CRED_<kimlik>=kullanici:parola -> (kullanici, parola); yoksa None. Geçersiz biçim ConfigError."""
    env = env if env is not None else _env()
    key = f"CAMERA_CRED_{camera_id}"
    raw = env.get(key)
    if raw is None:                                         # Windows süreç ortamı adları büyük harfe çevirir
        raw = env.get(key.upper())
    if raw is None or raw == "":
        return None
    user, sep, pw = raw.partition(":")
    if not sep or not user or any(ch in raw for ch in "\r\n"):
        raise ConfigError("credential_invalid", camera_id)
    return user, pw


def build_url(c: dict, cred) -> str:
    host = f"[{c['host']}]" if ":" in c["host"] else c["host"]
    auth = f"{quote(cred[0], safe='')}:{quote(cred[1], safe='')}@" if cred else ""
    return f"{c['scheme']}://{auth}{host}:{c['port']}{c['path']}"


def entries_for(cams: list, env: dict | None = None, store=None, embed: bool = True) -> tuple[list, dict, dict]:
    """Etkin kameralar -> ('[kimlik]Ad=adres' öğeleri, {kimlik: sürüm}, {kimlik: hata_kodu}).
    store modunda (FAZ 06-D) kimlik bilgisi depodan DOĞRULANIR; embed=False ise adrese GÖMÜLMEZ (dedektör ana süreci
    parolalı adres tutmaz; her kamera süreci kendi kaydını bağlanmadan önce okur — worker_source)."""
    env = _env() if env is None else env
    mode = credential_source(env)
    items, versions, errors = [], {}, {}
    for c in cams:
        if not c["enabled"]:
            continue
        try:
            cred = credential(c["camera_id"], env) if mode == "env" else \
                (store_credential(c["camera_id"], store) if c["credential_required"] else None)
        except ConfigError as exc:
            errors[c["camera_id"]] = exc.code
            continue
        if c["credential_required"] and cred is None:
            errors[c["camera_id"]] = "credential_missing"
            continue
        items.append(f"[{c['camera_id']}]{c['name']}={build_url(c, cred if (embed or mode == 'env') else None)}")
        versions[c["camera_id"]] = c["config_version"]
        cred = None                                         # ömür kısa: yalnız doğrulama/URL için
    return items, versions, errors


# ---------------------------------------------------------------- dosya (dedektör açılışı)
def config_path(env: dict | None = None) -> Path | None:
    v = ((env if env is not None else _env()).get("CAMERA_CONFIG_FILE") or "").strip()
    if not v:
        return None
    p = Path(v)
    return p if p.is_absolute() else HERE / p


def read_file(path: Path) -> list:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise ConfigError("config_file_missing") from None
    except OSError:
        raise ConfigError("config_file_unreadable") from None
    if len(raw) > MAX_BYTES:
        raise ConfigError("config_file_too_large")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ConfigError("config_file_corrupt") from None
    return validate_doc(doc)


def load_sources(path: Path, env: dict | None = None, store=None) -> tuple[list, dict]:
    """Dedektör açılışı: (öğeler, sürümler). Herhangi bir etkin kamerada kimlik bilgisi sorunu -> ConfigError
    (kod 2, fatal; kısmi başlatma veya eski kaynaklara sessiz dönüş yok). store modunda öğeler kimlik bilgisiz;
    depodan okuyacak kameralar publish_store_cameras ile kamera süreçlerine bildirilir."""
    env = _env() if env is None else env
    cams = read_file(path)
    items, versions, errors = entries_for(cams, env, store, embed=False)
    if errors:
        cid = sorted(errors)[0]
        raise ConfigError(errors[cid], cid, f"{len(errors)} kamera")
    publish_store_cameras([c["camera_id"] for c in cams if c["enabled"] and c["credential_required"]]
                          if credential_source(env) == "store" else [])
    return items, versions


def publish_store_cameras(cids: list) -> None:
    os.environ[STORE_ENV] = json.dumps(sorted(cids), separators=(",", ":"))


def scrub_env_credentials() -> int:
    """Açılışta kaynak listesi kurulduktan SONRA çağrılır: CAMERA_CRED_* süreç ortamından çıkarılır, böylece kamera
    süreçleri ve sonradan açılan süreçler düz metin parolayı ortamda devralmaz (env modunda adresler zaten kurulmuştur;
    store modunda hiç kullanılmaz). Döner: kaldırılan sayısı (değer okunmaz)."""
    keys = [k for k in os.environ if k.upper().startswith("CAMERA_CRED_")]
    for k in keys:
        os.environ.pop(k, None)
    return len(keys)


def worker_source(camera_id: str, source: str, store=None) -> str:
    """Kamera süreci: store modunda kaydını depodan okuyup adrese ekler (yalnız bu süreçte, bağlanmadan hemen önce;
    önbellek yok). Kayıt yok/bozuk/erişilemez -> ConfigError (kamera başlamaz, kod 2; anonim bağlanma denenmez)."""
    try:
        need = camera_id in json.loads(os.environ.get(STORE_ENV) or "[]")
    except ValueError:
        raise ConfigError("credential_list_invalid", camera_id) from None
    if not need:
        return source
    cred = store_credential(camera_id, store)
    if cred is None:
        raise ConfigError("credential_missing", camera_id)
    scheme, rest = source.split("://", 1)
    if "@" in rest.split("/", 1)[0]:
        raise ConfigError("source_has_userinfo", camera_id)       # beklenmez: dosyadan gelen adres kimlik bilgisizdir
    return f"{scheme}://{quote(cred[0], safe='')}:{quote(cred[1], safe='')}@{rest}"


def add_store_cameras(cids: list) -> None:
    """Depodan okuyacak kameraları mevcut listeye ekler (yönetilen + FAZ 06-D.1 eski kaynaklar)."""
    if cids:
        try:
            cur = json.loads(os.environ.get(STORE_ENV) or "[]")
        except ValueError:
            cur = []
        publish_store_cameras(sorted(set(cur) | set(cids)))


# ---------------------------------------------------------------- FAZ 06-D.1: eski VIDEO_SOURCES kaynakları
SOURCE_KEY = re.compile(r"^(?:YOUTUBE|SOURCE)_(\d+)$")
STORE_CAMERAS_KEY = "STORE_CREDENTIAL_CAMERAS"


def env_source_items(env) -> list:
    """Dedektörün .env kaynak listesi: VIDEO_SOURCES (virgülle) + YOUTUBE_n/SOURCE_n (numara sırasıyla). TEK
    ayrıştırıcı: detector.parse_sources ve geçiş/temizlik araçları bunu kullanır (kimlik/sıra iki yerde ayrı
    hesaplanmaz)."""
    raw = [x.strip() for x in (env.get("VIDEO_SOURCES") or "").split(",") if x.strip()]
    numbered = []
    for k, v in env.items():
        m = SOURCE_KEY.match(k)
        if m and v.strip():
            numbered.append((int(m.group(1)), v.strip()))
    return raw + [v for _, v in sorted(numbered)]


def embedded_secret(source) -> bool:
    """Adres içinde kimlik bilgisi (kullanıcı bilgisi '@' veya hassas sorgu parametresi) var mı? Değer okunmaz."""
    s = str(source).strip()
    if "://" not in s:
        return False
    try:
        p = urlsplit(s)
    except ValueError:
        return "@" in s.split("://", 1)[1].split("/", 1)[0]
    return "@" in p.netloc or any(k.lower() in SENSITIVE_KEYS for k, _ in parse_qsl(p.query, keep_blank_values=True))


def split_embedded(source: str):
    """FAZ 06-D.1: 'rtsp[s]://kullanici:parola@host[:port]/yol[?sorgu]' -> (kimlik bilgisiz adres, kullanıcı, parola).
    Kullanıcı/parola percent-decoding ile çözülür (OpenCV 4.10/FFmpeg adresteki kullanıcı bilgisini böyle çözer —
    sahte RTSP sunucusuyla ölçüldü; worker_source yeniden kodlar -> kameraya giden bilgi aynıdır). Adresin geri kalanı
    (host, port, yol, sorgu, fragment) BAYT BAYT korunur. Belirsiz/desteklenmeyen her biçim ConfigError (sabit kod;
    içerik yok) — tahminle dönüştürülmez:
      scheme_unsupported (rtsp/rtsps dışı), userinfo_ambiguous (birden fazla '@': urllib son, FFmpeg ilk '@'i kullanır),
      username_missing / password_missing, encoding_invalid (geçersiz UTF-8 kaçışı), credential_invalid (kontrol
      karakteri), host_invalid / port_invalid / url_invalid, query_secret_unsupported (token vb. sorgu parametresi:
      depo yalnız kullanıcı/parola tutar)."""
    s = str(source).strip()
    try:
        p = urlsplit(s)
    except ValueError:
        raise ConfigError("url_invalid") from None
    if p.scheme.lower() not in SCHEMES:
        raise ConfigError("scheme_unsupported")
    if any(k.lower() in SENSITIVE_KEYS for k, _ in parse_qsl(p.query, keep_blank_values=True)):
        raise ConfigError("query_secret_unsupported")
    if p.netloc.count("@") != 1:
        raise ConfigError("userinfo_ambiguous" if p.netloc.count("@") > 1 else "no_embedded_credential")
    userinfo, _, hostport = p.netloc.partition("@")
    user_raw, sep, pw_raw = userinfo.partition(":")
    if not user_raw:
        raise ConfigError("username_missing")
    if not sep or not pw_raw:
        raise ConfigError("password_missing")
    try:
        user, pw = (unquote_to_bytes(x).decode("utf-8") for x in (user_raw, pw_raw))
    except UnicodeDecodeError:
        raise ConfigError("encoding_invalid") from None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in user + pw):
        raise ConfigError("credential_invalid")
    try:
        port = p.port
    except ValueError:
        raise ConfigError("port_invalid") from None
    if not valid_host(p.hostname):
        raise ConfigError("host_invalid")
    i = s.find("://") + 3
    if s[i:i + len(p.netloc)] != p.netloc:
        raise ConfigError("url_invalid")
    clean = s[:i] + hostport + s[i + len(p.netloc):]
    q = urlsplit(clean)                                       # doğrulama: yalnız kullanıcı bilgisi çıkarıldı
    if q.username is not None or "@" in q.netloc or (q.scheme, q.hostname, q.port, q.path, q.query, q.fragment) != \
            (p.scheme, p.hostname, port, p.path, p.query, p.fragment):
        raise ConfigError("url_invalid")
    return clean, user, pw


def store_camera_ids(env: dict | None = None) -> list:
    """STORE_CREDENTIAL_CAMERAS=kimlik1,kimlik2 — VIDEO_SOURCES/SOURCE_n'de kimlik bilgisi depoda olan kameralar."""
    env = _env() if env is None else env
    ids = [x.strip() for x in (env.get(STORE_CAMERAS_KEY) or "").split(",") if x.strip()]
    if any(not CAMERA_ID.match(x) for x in ids) or len(set(ids)) != len(ids):
        raise ConfigError("store_cameras_invalid")
    return ids


def legacy_store_cameras(entries, env: dict | None = None, store=None) -> list:
    """Dedektör açılışı (FAZ 06-D.1): STORE_CREDENTIAL_CAMERAS'taki her kamera için — store modu şart, kamera kaynak
    listesinde olmalı (yazım hatası başka kameraya bağlanmaz), adresi rtsp/rtsps ve kimlik bilgisiz olmalı (adreste
    hâlâ bilgi varsa hangisinin geçerli olduğu belirsizdir), depoda kaydı olmalı. Herhangi biri -> ConfigError (kod 2;
    .env'e veya anonim bağlantıya düşülmez). Döner: kimlikler (kamera süreçleri kendi kaydını okur)."""
    env = _env() if env is None else env
    ids = store_camera_ids(env)
    if not ids:
        return []
    if credential_source(env) != "store":
        raise ConfigError("store_cameras_require_store_mode", ids[0])
    by_id = {cid: src for cid, _name, src in entries}
    for cid in ids:
        src = by_id.get(cid)
        if src is None:
            raise ConfigError("store_camera_unknown", cid)
        try:
            scheme = urlsplit(str(src).strip()).scheme.lower()
        except ValueError:
            raise ConfigError("url_invalid", cid) from None
        if scheme not in SCHEMES:
            raise ConfigError("scheme_unsupported", cid)
        if embedded_secret(src):
            raise ConfigError("source_has_userinfo", cid)
        if store_credential(cid, store) is None:
            raise ConfigError("credential_missing", cid)
    return ids


def publish_versions(versions: dict) -> None:
    """Kamera süreçleri (mp spawn) ortamı devralır: her kare meta'sına config_version eklenir."""
    os.environ[VERSIONS_ENV] = json.dumps(versions, separators=(",", ":"))


def version_for(camera_id: str):
    try:
        v = json.loads(os.environ.get(VERSIONS_ENV) or "{}").get(camera_id)
    except ValueError:
        return None
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def write_atomic(path: Path, doc: dict) -> None:
    """Önceki dosya .bak olarak saklanır (geri alma), yeni içerik tmp + os.replace ile yazılır."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def rollback(path: Path) -> bool:
    bak = path.with_name(path.name + ".bak")
    if not bak.exists():
        return False
    read_file(bak)                                          # bozuk yedeğe dönülmez
    tmp = path.with_name(path.name + ".swap")
    if path.exists():
        os.replace(path, tmp)
    os.replace(bak, path)
    if tmp.exists():
        os.replace(tmp, bak)                                 # yeni sürüm .bak olur (geri alma geri alınabilir)
    return True


# ---------------------------------------------------------------- dashboard
def _request(method: str, path: str, body: dict | None = None, *, url=None, token=None, timeout=10.0):
    url = (url or detector_env.dashboard_url()).rstrip("/") + path
    token = detector_env.env_token() if token is None else token
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"X-Token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ConfigError("dashboard_auth_failed" if exc.code in (401, 403) else f"dashboard_http_{exc.code}") from None
    except (urllib.error.URLError, OSError):
        raise ConfigError("dashboard_unreachable") from None
    if len(raw) > MAX_BYTES:
        raise ConfigError("dashboard_response_too_large")
    try:
        return json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, ValueError):
        raise ConfigError("dashboard_response_invalid") from None


def fetch(**kw) -> list:
    return validate_doc(_request("GET", "/ingest/cameras/config", **kw))


def report(results: dict, **kw) -> None:
    _request("POST", "/ingest/cameras/report", {"schema": REPORT_SCHEMA, "cameras": results}, **kw)


def file_doc(cams: list) -> dict:
    return {"schema": SCHEMA, "synced_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cameras": cams}


def sync(path: Path, *, dry_run=False, env=None, out=print, **kw) -> int:
    """Döner: 0 hazırlandı (veya kuru çalıştırma), 1 kamera hatası (dosya yazılmadı), 2 dashboard/doğrulama hatası."""
    try:
        cams = fetch(**kw)
    except ConfigError as exc:
        out(f"HATA: istenen yapılandırma alınamadı ({exc.code}); bu bilgisayardaki dosya DEĞİŞMEDİ.")
        return 2
    try:
        mode = credential_source(env)
        items, versions, errors = entries_for(cams, env, embed=False)   # parolalı adres sync'te KURULMAZ
    except ConfigError as exc:
        out(f"HATA: kimlik bilgisi kaynağı geçersiz ({exc.code}); bu bilgisayardaki dosya DEĞİŞMEDİ.")
        return 2
    if not errors:
        import camlock                                         # aynı fiziksel kaynak iki kimlikle (FAZ 05-B kuralı)
        ents = [(it.split("]", 1)[0][1:], "", it.split("=", 1)[1]) for it in items]
        for first, dup in camlock.duplicate_sources(ents):
            errors[dup] = "duplicate_source"
    for c in cams:
        mark = "pasif" if not c["enabled"] else ("HATA " + errors[c["camera_id"]]) if c["camera_id"] in errors \
            else "hazır"
        out(f"  [{c['camera_id']}] {c['name']}  sürüm {c['config_version']}  {mark}")
    if dry_run:
        out(f"Kuru çalıştırma: {len(cams)} kamera, {len(errors)} sorun; dosya yazılmadı, dashboard'a bildirilmedi.")
        return 1 if errors else 0
    if errors:
        results = {cid: {"version": next(c["config_version"] for c in cams if c["camera_id"] == cid),
                         "result": "failed", "reason": code} for cid, code in errors.items()}
        try:
            report(results, **kw)
        except ConfigError as exc:
            out(f"UYARI: sonuç dashboard'a bildirilemedi ({exc.code}).")
        out(f"HATA: {len(errors)} kamerada sorun var; {path.name} YAZILMADI, çalışan yapılandırma değişmedi. "
            + ("Kimlik bilgisi için: python camconfig.py set-credential <kimlik> (dedektörü çalıştıran Windows "
               "hesabıyla)." if mode == "store" else
               "Kimlik bilgisi için detector/.env içinde CAMERA_CRED_<kimlik>=kullanici:parola tanımlayın "
               "(önerilen: güvenli depo, bkz. migrate-credentials)."))
        return 1
    write_atomic(path, file_doc(cams))
    try:
        report({c["camera_id"]: {"version": c["config_version"], "result": "staged", "reason": None} for c in cams},
               **kw)
    except ConfigError as exc:
        out(f"UYARI: dosya yazıldı ama dashboard'a bildirilemedi ({exc.code}); dashboard 'beklemede' gösterebilir.")
    out(f"Yazıldı: {path} ({sum(c['enabled'] for c in cams)} etkin kamera). UYGULAMAK İÇİN dedektörü yeniden başlatın: "
        "python supervisor.py stop  ->  python supervisor.py run   (geri almak: python camconfig.py rollback)")
    if config_path(env) is None:
        out("UYARI: CAMERA_CONFIG_FILE tanımlı değil; dedektör bu dosyayı OKUMAZ. detector/.env içine "
            f"CAMERA_CONFIG_FILE={path.name} ekleyin.")
    return 0


def status(path: Path, out=print, **kw) -> int:
    try:
        local = {c["camera_id"]: c for c in read_file(path)}
    except ConfigError as exc:
        local = {}
        out(f"Bu bilgisayarda yapılandırma dosyası yok/okunamadı ({exc.code}).")
    try:
        remote = {c["camera_id"]: c for c in fetch(**kw)}
    except ConfigError as exc:
        out(f"Dashboard'a ulaşılamadı ({exc.code}).")
        remote = {}
    env = _env()
    try:
        mode = credential_source(env)
    except ConfigError as exc:
        out(f"HATA: {exc.code}")
        return 2
    out(f"Kimlik bilgisi kaynağı: {'güvenli depo (Windows Credential Manager)' if mode == 'store' else '.env (düz metin)'}")
    for cid in sorted(set(local) | set(remote)):
        lv, rv = (local.get(cid) or {}).get("config_version"), (remote.get(cid) or {}).get("config_version")
        try:
            cred = "var" if (credential(cid, env) if mode == "env" else store_credential(cid)) else "yok"
        except ConfigError as exc:
            cred = f"kullanılamıyor ({exc.code})"
        out(f"  [{cid}] bu bilgisayar {lv}  dashboard {rv}  {'GÜNCEL' if lv == rv else 'FARKLI (sync gerekli)'}  "
            f"kimlik bilgisi {cred}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python camconfig.py", description="Dashboard kamera yapılandırması (FAZ 06-C)")
    ap.add_argument("--file", help="yapılandırma dosyası (varsayılan: CAMERA_CONFIG_FILE veya detector/cameras.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="istenen yapılandırmayı çek, doğrula ve yaz (dedektör yeniden başlatılınca uygulanır)")
    s.add_argument("--dry-run", action="store_true")
    sub.add_parser("status")
    sub.add_parser("rollback")
    # FAZ 06-D kimlik bilgisi yönetimi (parola ASLA argüman olarak alınmaz; bkz. credops.py)
    c = sub.add_parser("set-credential", help="kamera kimlik bilgisini güvenli depoya yaz (parola görünmez sorulur)")
    c.add_argument("camera_id")
    c.add_argument("--username", help="kamera kullanıcı adı (verilmezse sorulur)")
    sub.add_parser("credential-status", help="kayıt var/yok/bozuk ve son güncelleme (gizli değer gösterilmez)")
    c = sub.add_parser("remove-credential", help="depodaki kaydı sil (kimlik yazılarak onaylanır)")
    c.add_argument("camera_id")
    c = sub.add_parser("migrate-credentials", help=".env CAMERA_CRED_* -> güvenli depo (varsayılan kuru çalıştırma)")
    c.add_argument("--env-file", help="varsayılan: dedektörün .env dosyası")
    c.add_argument("--apply", action="store_true")
    c.add_argument("--replace-existing", action="store_true", help="depoda farklı değer varsa bilinçli değiştir")
    c.add_argument("--confirm-id", action="append", default=[], metavar="KİMLİK",
                   help="türetilmiş (sıra/adres) kimliği dashboard'da doğruladım (VIDEO_SOURCES; tekrarlanabilir)")
    c = sub.add_parser("clean-env-credentials", help=".env'den düz metin kimlik bilgisini kaldır (ayrı, onaylı)")
    c.add_argument("--env-file")
    c.add_argument("--apply", action="store_true")
    c.add_argument("--inventory", action="append", default=[], help="düz metin kopya aranacak ek klasör (yalnız ad)")
    c.add_argument("--confirm-id", action="append", default=[], metavar="KİMLİK")
    c.add_argument("--camera", action="append", default=[], metavar="KİMLİK",
                   help="yalnız bu kameranın adresini temizle (kamera kamera geçiş; CAMERA_CRED_* satırlarına dokunmaz)")
    a = ap.parse_args(argv)
    if a.cmd in ("set-credential", "credential-status", "remove-credential", "migrate-credentials",
                 "clean-env-credentials"):
        import credops
        envf = Path(getattr(a, "env_file", None) or detector_env.env_file() or HERE / ".env")
        if a.cmd == "set-credential":
            return credops.set_credential(a.camera_id, a.username)
        if a.cmd == "credential-status":
            return credops.credential_status()
        if a.cmd == "remove-credential":
            return credops.remove_credential(a.camera_id)
        if a.cmd == "migrate-credentials":
            return credops.migrate(envf, apply=a.apply, replace_existing=a.replace_existing, confirm_ids=a.confirm_id)
        return credops.clean_env(envf, apply=a.apply, inventory_dirs=a.inventory, confirm_ids=a.confirm_id,
                                 cameras=a.camera)
    path = Path(a.file) if a.file else (config_path() or HERE / "cameras.json")
    if a.cmd == "sync":
        return sync(path, dry_run=a.dry_run)
    if a.cmd == "status":
        return status(path)
    try:
        ok = rollback(path)
    except ConfigError as exc:
        print(f"HATA: yedek dosya bozuk ({exc.code}); geri alınmadı.")
        return 2
    print("Önceki yapılandırmaya dönüldü; uygulamak için dedektörü yeniden başlatın." if ok else "Yedek (.bak) yok.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
