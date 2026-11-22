"""FAZ 06-C kamera yönetimi — dashboard tarafı saf mantık (yalnız standart kütüphane; DB/FastAPI yok).

1. Girdi doğrulama ve normalizasyon. Kaynak KİMLİK BİLGİSİZ tutulur: şema (rtsp/rtsps) + host + port + yol(+sorgu).
   Normalizasyon dedektörün FAZ 05-B kamera kilidiyle aynıdır (küçük harf host, varsayılan port açık, sondaki / atılır,
   sorgu sıralı); böylece "yinelenen kamera" denetimi dashboard'da ve dedektörde aynı kaynağı aynı sayar. Kimlik bilgisi
   taşıyabilecek her girdi (kullanıcı@, token=... sorgu parametresi) REDDEDİLİR ve hata mesajında geri yazılmaz.
2. Yapılandırma uygulama durumu: kayıtlı (istenen) yapılandırma ile dedektörde uygulanan ayrıdır.
   PENDING / APPLIED / FAILED (+ NOT_MANAGED: .env ile tanımlı eski kamera). Bkz. config_state.
3. Bağlantı testi (SSRF korumalı): yalnız rtsp/rtsps, yalnız operatörün tanımladığı ağlar (CAMERA_ALLOWED_NETWORKS) ve
   portlar; geri döngü, bağlantı-yerel/bulut metadata, Docker iç ağları ve tek etiketli/iç adlar HER ZAMAN reddedilir.
   DNS bir kez çözülür, TÜM adresler denetlenir, bağlantı doğrulanan IP'ye yapılır (yeniden çözümleme/rebinding yok);
   RTSP yönlendirmesi izlenmez. Kimlik bilgisi KULLANILMAZ (dashboard'da yoktur): test yalnız ağ erişimi + RTSP sunucusu
   yanıtını sınar, görüntü akışını veya parolayı doğrulamaz. Test DASHBOARD CONTAINER'ının ağından yapılır; dedektör
   bilgisayarının erişimi farklı olabilir."""
import ipaddress
import re
import socket
import ssl
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from urllib.parse import parse_qsl, urlencode

SCHEMES = ("rtsp", "rtsps")
DEFAULT_PORTS = {"rtsp": 554, "rtsps": 322}                     # detector/camlock.DEFAULT_PORTS ile aynı
CAMERA_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
NAME_BAD = re.compile(r"[=\[\]\x00-\x1f\x7f]")
CTRL = re.compile(r"[\x00-\x1f\x7f]")
HOSTNAME = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
PATH_CHARS = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:%/-]{0,400}$")
QUERY_CHARS = re.compile(r"^[A-Za-z0-9._~!$&'()*+,;=:%/?-]{0,200}$")
SENSITIVE_KEYS = {"password", "passwd", "pass", "pwd", "user", "username", "login", "token", "access_token", "auth",
                  "authorization", "key", "apikey", "api_key", "secret", "signature", "sig", "credential",
                  "credentials", "session", "sessionid"}           # detector/protocol.SENSITIVE_KEYS ile aynı
BLOCKED_NAMES = ("localhost", "host.docker.internal", "gateway.docker.internal", "kubernetes.docker.internal",
                 "metadata", "metadata.google.internal")
BLOCKED_SUFFIXES = (".internal", ".localhost", ".docker", ".local.docker")
# Operatör izin listesi ne olursa olsun reddedilenler (yalnız testlerde politika nesnesiyle değiştirilebilir)
HARD_DENY = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128", "0.0.0.0/8", "::/128", "169.254.0.0/16", "fe80::/10", "224.0.0.0/4", "ff00::/8",
    "240.0.0.0/4", "100.100.100.200/32", "fd00:ec2::254/128",      # bulut metadata (169.254.169.254 yukarıda)
    "192.168.65.0/24",                                             # Docker Desktop iç VM ağı
    "172.17.0.0/16",                                               # docker0 köprüsü
    "172.31.250.0/28"))                                            # bu projenin LAN vekil ağı (docker-compose.lan.yml)


class Invalid(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field, self.message = field, message


# ---------------------------------------------------------------- doğrulama / normalizasyon
def camera_id(v) -> str:
    if not isinstance(v, str) or not CAMERA_ID.match(v):
        raise Invalid("camera_id", "Kamera kimliği yalnız harf, rakam, _ ve - içerebilir (en fazla 40 karakter).")
    return v


def display_name(v) -> str:
    v = v.strip() if isinstance(v, str) else ""
    if not 1 <= len(v) <= 120 or NAME_BAD.search(v):
        raise Invalid("name", "Kamera adı 1-120 karakter olmalı; = [ ] ve kontrol karakterleri kullanılamaz.")
    return v


def site(v):
    if v is None:
        return None
    v = v.strip() if isinstance(v, str) else None
    if v is None or len(v) > 120 or CTRL.search(v):
        raise Invalid("site", "Saha/bölüm en fazla 120 karakter olmalı.")
    return v or None


def _ip(host: str):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def host_name(v) -> str:
    """Host: IP (v4/v6, köşeli parantezsiz) veya FQDN. Kullanıcı bilgisi, port, yol, tek etiketli ad, iç ad reddedilir."""
    raw = v.strip() if isinstance(v, str) else ""
    h = raw[1:-1] if raw.startswith("[") and raw.endswith("]") else raw
    if "@" in h or "/" in h or " " in h:
        raise Invalid("host", "Adres alanına yalnız IP veya ana makine adı yazın (kullanıcı adı/parola ve yol yazılamaz).")
    ip = _ip(h)
    if ip is not None:
        return str(ip)
    h = h.lower().rstrip(".")
    if not HOSTNAME.match(h):
        raise Invalid("host", "Geçersiz IP adresi veya ana makine adı.")
    if "." not in h or h in BLOCKED_NAMES or h.endswith(BLOCKED_SUFFIXES):
        raise Invalid("host", "Bu ana makine adına izin verilmez (yerel/iç servis adı). Kameranın IP adresini veya tam "
                              "alan adını yazın.")
    return h


def port(v, scheme: str) -> int:
    if v is None or v == "":
        return DEFAULT_PORTS[scheme]
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 65535:
        raise Invalid("port", "Port 1-65535 arasında olmalı.")
    return v


def path(v) -> str:
    """Yol + isteğe bağlı sorgu. Hassas sorgu anahtarları (token, password ...) ve '@' reddedilir; sondaki / atılır,
    sorgu parametreleri sıralanır (kilit normalizasyonu)."""
    if v is None:
        v = "/"
    v = (v or "/").strip() if isinstance(v, str) else None
    if v is None:
        raise Invalid("path", "Geçersiz yol.")
    if not v.startswith("/"):
        v = "/" + v
    p, _, q = v.partition("?")
    if "@" in v or "#" in v or not PATH_CHARS.match(p) or not QUERY_CHARS.match(q):
        raise Invalid("path", "Yol yalnız URL karakterleri içerebilir; '@' ve '#' kullanılamaz.")
    pairs = parse_qsl(q, keep_blank_values=True)
    if any(k.lower() in SENSITIVE_KEYS for k, _ in pairs):
        raise Invalid("path", "Kimlik bilgisi (kullanıcı, parola, token) adrese yazılamaz; parola dedektör "
                              "bilgisayarında tanımlanır.")
    p = re.sub(r"/+$", "", p) or "/"
    return p + (f"?{urlencode(sorted(pairs))}" if pairs else "")


def source(scheme, host, port_v, path_v) -> dict:
    s = scheme.lower() if isinstance(scheme, str) else ""
    if s not in SCHEMES:
        raise Invalid("scheme", "Yalnız rtsp ve rtsps desteklenir.")
    return {"scheme": s, "host": host_name(host), "port": port(port_v, s), "path": path(path_v)}


# ---------------------------------------------------------------- yapılandırma uygulama durumu
# Kamera düzeyinde yapılandırma kaynaklı ölümcül nedenler (camhealth kategorileri) -> FAILED
CONFIG_FATAL = {"configuration": "detector_config_invalid", "instance_conflict": "duplicate_camera_elsewhere",
                "camera_lock_unavailable": "camera_lock_unavailable"}
CONFIG_STATES = ("PENDING", "APPLIED", "FAILED", "NOT_MANAGED")


def config_state(cfg: dict | None, live: dict) -> dict:
    """cfg: camera_configs satırı (yoksa yönetilmiyor). live: reported_version (dedektörün son karede bildirdiği
    config_version; dashboard yeniden başlayınca ilk kareye kadar None), fresh (taze kare), health_state/_reason.
    Kurallar: HTTP 2xx veya kayıt, uygulandı anlamına GELMEZ; APPLIED yalnız dedektörün bildirdiği sürüm istenenle
    aynıysa (etkin) ya da host'ta hazırlanmış ve kamera artık veri göndermiyorsa (pasif)."""
    if cfg is None:
        return {"state": "NOT_MANAGED", "reason": "legacy_env"}
    v, sv, sr = cfg["config_version"], cfg.get("sync_version"), cfg.get("sync_result")
    if sr == "failed" and sv == v:
        return {"state": "FAILED", "reason": cfg.get("sync_reason") or "sync_failed"}
    staged = sr == "staged" and sv == v
    waiting = "awaiting_restart" if staged else "awaiting_sync"
    rv = live.get("reported_version")
    if cfg["desired_enabled"]:
        if rv == v:
            if live.get("health_state") == "FATAL" and live.get("health_reason") in CONFIG_FATAL:
                return {"state": "FAILED", "reason": CONFIG_FATAL[live["health_reason"]]}
            return {"state": "APPLIED", "reason": None}
        if staged and live.get("health_state") == "FATAL" and live.get("health_reason") in CONFIG_FATAL:
            return {"state": "FAILED", "reason": CONFIG_FATAL[live["health_reason"]]}
        return {"state": "PENDING", "reason": waiting if rv is None or rv < v else "version_mismatch"}
    if live.get("fresh"):
        return {"state": "PENDING", "reason": waiting}                    # pasif istendi ama hâlâ çalışıyor
    return {"state": "APPLIED", "reason": None} if staged else {"state": "PENDING", "reason": "awaiting_sync"}


# ---------------------------------------------------------------- bağlantı testi (SSRF korumalı)
def _nets(spec: str) -> tuple:
    out = []
    for part in (spec or "").split(","):
        part = part.strip()
        if part:
            out.append(ipaddress.ip_network(part, strict=False))   # geçersiz değer açılışı durdurur
    return tuple(out)


class Policy:
    """allowed: operatörün kamera ağları (boş = test KAPALI). ports: izinli portlar. deny: her zaman reddedilenler."""

    def __init__(self, allowed=(), ports=(554, 8554, 322), deny=HARD_DENY, resolver=None, dns_timeout=2.0):
        self.allowed, self.ports, self.deny = tuple(allowed), tuple(ports), tuple(deny)
        self.resolver = resolver or (lambda h, p: [ai[4][0] for ai in socket.getaddrinfo(h, p, type=socket.SOCK_STREAM)])
        self.dns_timeout = dns_timeout
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rtsp-dns")

    @classmethod
    def from_env(cls, environ) -> "Policy":
        ports = tuple(int(p) for p in (environ.get("CAMERA_ALLOWED_PORTS") or "554,8554,322").split(",") if p.strip())
        return cls(_nets(environ.get("CAMERA_ALLOWED_NETWORKS", "")), ports)

    @property
    def configured(self) -> bool:
        return bool(self.allowed)

    def ip_allowed(self, ip) -> bool:
        ip = ip.ipv4_mapped if getattr(ip, "ipv4_mapped", None) else ip
        if any(ip in n for n in self.deny if n.version == ip.version):
            return False
        return any(ip in n for n in self.allowed if n.version == ip.version)

    def check(self, host: str, port_v: int) -> tuple:
        """(sonuç kodu | None, doğrulanmış IP listesi)."""
        if not self.configured:
            return "policy_not_configured", []
        if port_v not in self.ports:
            return "port_not_allowed", []
        ip = _ip(host)
        if ip is not None:
            return (None, [str(ip)]) if self.ip_allowed(ip) else ("target_denied", [])
        fut = self._pool.submit(self.resolver, host, port_v)
        try:
            addrs = list(dict.fromkeys(fut.result(timeout=self.dns_timeout)))
        except FutureTimeout:
            return "dns_timeout", []
        except (OSError, UnicodeError):
            return "dns_failed", []
        if not addrs:
            return "dns_failed", []
        if not all(self.ip_allowed(ipaddress.ip_address(a.split("%")[0])) for a in addrs):
            return "target_denied", []                   # tek bir izin dışı adres bile -> ret (rebinding)
        return None, addrs


class Limiter:
    """Kullanıcı başına dakikada en çok `per_min` test, aynı anda en çok `concurrent` test (süreç geneli)."""

    def __init__(self, per_min: int = 6, concurrent: int = 2, clock=time.monotonic):
        self.per_min, self.clock = per_min, clock
        self.sem = threading.BoundedSemaphore(concurrent)
        self.hits = defaultdict(deque)
        self.lock = threading.Lock()

    def acquire(self, user_id) -> bool:
        now = self.clock()
        with self.lock:
            q = self.hits[user_id]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.per_min:
                return False
            if not self.sem.acquire(blocking=False):
                return False
            q.append(now)
            return True

    def release(self) -> None:
        self.sem.release()


def probe(src: dict, policy: Policy, timeout: float = 3.0, max_bytes: int = 4096) -> dict:
    """Kimlik bilgisiz RTSP OPTIONS. Sonuç yalnız sabit sözlük kodu + RTSP durum kodu (yanıt metni geri dönmez)."""
    t0 = time.perf_counter()
    out = {"result": None, "rtsp_status": None, "elapsed_ms": None, "address": None, "tested_from": "dashboard"}

    def done(code):
        out["result"], out["elapsed_ms"] = code, round((time.perf_counter() - t0) * 1e3, 1)
        return out
    code, addrs = policy.check(src["host"], src["port"])
    if code:
        return done(code)
    ip = addrs[0]
    out["address"] = ip
    deadline = time.monotonic() + timeout
    sock = None
    try:
        sock = socket.create_connection((ip, src["port"]), timeout=timeout)
        if src["scheme"] == "rtsps":
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # kamera sertifikaları çoğunlukla öz imzalı
            try:
                sock = ctx.wrap_socket(sock, server_hostname=None if _ip(src["host"]) else src["host"])
            except (ssl.SSLError, OSError):
                return done("tls_failed")
        hp = f"[{src['host']}]" if ":" in src["host"] else src["host"]
        req = (f"OPTIONS {src['scheme']}://{hp}:{src['port']}{src['path']} RTSP/1.0\r\nCSeq: 1\r\n"
               f"User-Agent: PPE-Dashboard-Probe/1\r\n\r\n")
        sock.sendall(req.encode("ascii", "strict"))
        buf = b""
        while b"\r\n" not in buf and len(buf) < max_bytes:
            left = deadline - time.monotonic()
            if left <= 0:
                return done("timeout")
            sock.settimeout(left)
            chunk = sock.recv(max_bytes - len(buf))
            if not chunk:
                break
            buf += chunk
    except socket.timeout:
        return done("timeout")
    except ConnectionRefusedError:
        return done("refused")
    except OSError:
        return done("unreachable")
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    m = re.match(rb"^RTSP/1\.\d (\d{3})", buf)
    if not m:
        return done("not_rtsp" if buf else "no_response")
    st = int(m.group(1))
    out["rtsp_status"] = st
    if 200 <= st < 300:
        return done("rtsp_ok")
    if st in (401, 403):
        return done("rtsp_auth_required")
    if 300 <= st < 400:
        return done("redirect_not_followed")
    return done("rtsp_error_status")
