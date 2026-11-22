"""FAZ 06-D kamera kimlik bilgisi deposu: Windows Credential Manager (Generic Credentials), yalnız ctypes (bağımlılık yok).

Neden Credential Manager (DPAPI ile özel dosya yerine): şifreleme (kullanıcı kapsamlı DPAPI), kullanıcıya özel saklama,
erişim denetimi ve kayıt başına atomik yazma işletim sistemindedir; projede yeni dosya biçimi, ACL veya atomik yazma
kodu yazılmaz. Kayıt: TargetName '<ad alanı>/camera/<kamera_kimliği>', Type GENERIC, Persist LOCAL_MACHINE (kayıt bu
makinede, YALNIZ bu Windows hesabında kalır; dolaşan profille başka makineye gitmez). UserName = kameranın kullanıcı
adı; CredentialBlob = UTF-8 JSON {"v": 1, "cid": <kimlik>, "p": <parola>} — cid kaydın yanlış hedefe kopyalanmasını
yakalar. Comment yalnız sabit açıklamadır.

Güvenlik sınırları (abartılmaz):
  - Aynı Windows hesabında çalışan her süreç kaydı okuyabilir; hesabın veya yönetici ayrıcalığının ele geçirilmesine
    karşı koruma DEĞİLDİR. Korunan: diğer kullanıcılar, Git, yedek dosyaları, dashboard, kopyalanan disk/profil dosyası
    (hesap parolası/anahtarı olmadan çözülemez).
  - Kayıt hesaba bağlıdır: dedektörü başka hesapla (hizmet hesabı, Görev Zamanlayıcı 'parola saklamadan' / S4U) çalıştırmak
    kayıtları görünmez/erişilemez yapar -> fail-closed (eksik/erişilemez). Başka makineye taşınamaz: yeniden girilir.
  - Python'da çözülmüş değerlerin bellekten silindiği GARANTİ EDİLMEZ (str değişmezdir, çöp toplayıcı kopyalar
    bırakabilir); yalnız ömür kısa tutulur (kamera süreci kendi kaydını bağlanmadan hemen önce okur, önbellek yok).
Windows dışında 'store' modu desteklenmez (açık hata; sessizce düz metne dönülmez)."""
import json
import os
import re
import sys
from datetime import datetime, timezone

CAMERA_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
SCHEMA_V = 1
MAX_BLOB = 2560                      # CRED_MAX_CREDENTIAL_BLOB_SIZE (5 * 512)
MAX_USER = 256
COMMENT = "PPE kamera kimlik bilgisi (camconfig.py set-credential)"


class CredentialError(Exception):
    """code: sabit sözlük; ileti ASLA kimlik bilgisi içermez."""

    def __init__(self, code: str, camera_id: str | None = None):
        super().__init__(code + (f" [{camera_id}]" if camera_id else ""))
        self.code, self.camera_id = code, camera_id


def namespace() -> str:
    ns = (os.getenv("PPE_CREDENTIAL_NAMESPACE") or "PPE-Detector").strip()
    if not re.match(r"^[A-Za-z0-9._-]{1,64}$", ns):
        raise CredentialError("namespace_invalid")
    return ns


def _check_id(cid: str) -> str:
    if not isinstance(cid, str) or not CAMERA_ID.match(cid):
        raise CredentialError("camera_id_invalid")
    return cid


def encode(cid: str, user: str, password: str) -> bytes:
    if not isinstance(user, str) or not user or len(user) > MAX_USER or any(c in user for c in "\r\n\x00"):
        raise CredentialError("username_invalid", cid)
    if not isinstance(password, str) or not password or "\x00" in password:
        raise CredentialError("password_invalid", cid)
    blob = json.dumps({"v": SCHEMA_V, "cid": cid, "p": password}, separators=(",", ":")).encode("utf-8")
    if len(blob) > MAX_BLOB:
        raise CredentialError("password_too_long", cid)
    return blob


def decode(cid: str, user, blob: bytes) -> tuple[str, str]:
    """Bozuk/uyumsuz kayıt -> credential_corrupt (içerik iletiye yazılmaz)."""
    try:
        d = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise CredentialError("credential_corrupt", cid) from None
    if not isinstance(d, dict) or d.get("v") != SCHEMA_V or d.get("cid") != cid or not isinstance(d.get("p"), str) \
            or not d["p"] or not isinstance(user, str) or not user:
        raise CredentialError("credential_corrupt", cid)
    return user, d["p"]


# ---------------------------------------------------------------- Windows Credential Manager (ctypes)
ERROR_NOT_FOUND = 1168
UNAVAILABLE_ERRORS = {5: "access_denied", 1312: "no_logon_session", 1004: "invalid_flags", 2: "file_not_found"}


class WindowsCredentialStore:
    """Credential Manager. Her çağrı işletim sistemine gider (süreç içi önbellek YOK)."""
    name = "windows-credential-manager"

    def __init__(self):
        if os.name != "nt":
            raise CredentialError("store_unsupported_platform")
        import ctypes
        from ctypes import wintypes as w
        self._c, self._w = ctypes, w

        class FILETIME(ctypes.Structure):
            _fields_ = [("lo", w.DWORD), ("hi", w.DWORD)]

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [("Flags", w.DWORD), ("Type", w.DWORD), ("TargetName", w.LPWSTR), ("Comment", w.LPWSTR),
                        ("LastWritten", FILETIME), ("CredentialBlobSize", w.DWORD),
                        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", w.DWORD),
                        ("AttributeCount", w.DWORD), ("Attributes", ctypes.c_void_p), ("TargetAlias", w.LPWSTR),
                        ("UserName", w.LPWSTR)]
        self.CRED = CREDENTIAL
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        P = ctypes.POINTER(CREDENTIAL)
        self._read = adv.CredReadW
        self._read.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(P)]
        self._read.restype = w.BOOL
        self._write = adv.CredWriteW
        self._write.argtypes = [P, w.DWORD]
        self._write.restype = w.BOOL
        self._delete = adv.CredDeleteW
        self._delete.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD]
        self._delete.restype = w.BOOL
        self._enum = adv.CredEnumerateW
        self._enum.argtypes = [w.LPCWSTR, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.POINTER(ctypes.POINTER(P))]
        self._enum.restype = w.BOOL
        self._free = adv.CredFree
        self._free.argtypes = [ctypes.c_void_p]
        self._free.restype = None
        self.prefix = f"{namespace()}/camera/"

    def _fail(self, op: str, cid=None):
        err = self._c.get_last_error()
        if err in UNAVAILABLE_ERRORS:
            raise CredentialError("store_unavailable", cid)          # yanlış hesap / profil yüklü değil / erişim yok
        raise CredentialError(f"store_error_{op}", cid)

    @staticmethod
    def _iso(ft) -> str | None:
        v = (ft.hi << 32) | ft.lo
        if not v:
            return None
        return datetime.fromtimestamp((v - 116444736000000000) / 1e7, timezone.utc).isoformat(timespec="seconds") \
            .replace("+00:00", "Z")

    def _get_raw(self, cid: str):
        c = self._c
        p = c.POINTER(self.CRED)()
        if not self._read(self.prefix + cid, 1, 0, c.byref(p)):
            if c.get_last_error() == ERROR_NOT_FOUND:
                return None
            self._fail("read", cid)
        try:
            cr = p.contents
            blob = bytes(c.string_at(cr.CredentialBlob, cr.CredentialBlobSize)) if cr.CredentialBlobSize else b""
            return cr.UserName, blob, self._iso(cr.LastWritten)
        finally:
            self._free(p)

    def get(self, cid: str):
        """(kullanıcı, parola) veya None (kayıt yok). Bozuk -> credential_corrupt; erişilemez -> store_unavailable."""
        raw = self._get_raw(_check_id(cid))
        return None if raw is None else decode(cid, raw[0], raw[1])

    def info(self, cid: str) -> dict:
        """Gizli değer DÖNMEZ: {exists, valid, updated_at, error}."""
        try:
            raw = self._get_raw(_check_id(cid))
        except CredentialError as exc:
            return {"exists": None, "valid": False, "updated_at": None, "error": exc.code}
        if raw is None:
            return {"exists": False, "valid": False, "updated_at": None, "error": None}
        try:
            decode(cid, raw[0], raw[1])
            ok, err = True, None
        except CredentialError as exc:
            ok, err = False, exc.code
        return {"exists": True, "valid": ok, "updated_at": raw[2], "error": err}

    def put(self, cid: str, user: str, password: str) -> None:
        self._put_blob(_check_id(cid), user, encode(cid, user, password))

    def _put_blob(self, cid: str, user: str, blob: bytes) -> None:
        c = self._c
        buf = (c.c_ubyte * len(blob)).from_buffer_copy(blob)
        cr = self.CRED(Flags=0, Type=1, TargetName=self.prefix + cid, Comment=COMMENT, CredentialBlobSize=len(blob),
                       CredentialBlob=c.cast(buf, c.POINTER(c.c_ubyte)), Persist=2, AttributeCount=0,
                       Attributes=None, TargetAlias=None, UserName=user)
        try:
            if not self._write(c.byref(cr), 0):
                self._fail("write", cid)
        finally:
            c.memset(buf, 0, len(blob))                               # en iyi çaba: ctypes tamponu sıfırlanır

    def delete(self, cid: str) -> bool:
        if not self._delete(self.prefix + _check_id(cid), 1, 0):
            if self._c.get_last_error() == ERROR_NOT_FOUND:
                return False
            self._fail("delete", cid)
        return True

    def list_ids(self) -> list:
        c, w = self._c, self._w
        n = w.DWORD()
        arr = c.POINTER(c.POINTER(self.CRED))()
        if not self._enum(self.prefix + "*", 0, c.byref(n), c.byref(arr)):
            if c.get_last_error() == ERROR_NOT_FOUND:
                return []
            self._fail("list")
        try:
            out = []
            for i in range(n.value):
                t = arr[i].contents.TargetName or ""
                cid = t[len(self.prefix):] if t.startswith(self.prefix) else ""
                if CAMERA_ID.match(cid):
                    out.append(cid)
            return sorted(out)
        finally:
            self._free(arr)


def open_store():
    """Platformun güvenli deposu. Windows dışı: store_unsupported_platform (macOS Keychain / Linux Secret Service
    bu fazda GELİŞTİRİLMEDİ ve desteklendiği iddia edilmez)."""
    if sys.platform != "win32":
        raise CredentialError("store_unsupported_platform")
    return WindowsCredentialStore()
