"""Supervisor'ın çocuk süreç yönetimi (FAZ 05). torch/cv2 içermez; yalnız standart kütüphane + ctypes (psutil varsa
yalnız ölçüm için kullanılır).

Kimlik ve sahiplik (PID'e güvenilmez):
  - Windows: dedektör bir Job Object'e alınır (JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE). Dedektörün açtığı kamera
    süreçleri işletim sistemi tarafından OTOMATİK olarak aynı job'a girer. Sonlandırma yalnız TerminateJobObject ile
    yapılır: yalnız bu job'un üyeleri etkilenir; PID yeniden kullanımı, isim eşleşmesi veya başka projelerin
    python/docker/postgres süreçleri hiçbir koşulda hedeflenemez. Supervisor beklenmedik biçimde ölürse job tanıtıcısı
    kapanır ve işletim sistemi dedektör ağacını sonlandırır (denetimsiz yetim süreç kalmaz).
  - POSIX (macOS): dedektör yeni oturumda (setsid) başlar; süreç grubu = lider PID. Lider henüz toplanmadığı
    (Popen.poll None) sürece PID yeniden kullanılamaz; killpg yalnız o gruba gider.
Kabuk kullanılmaz (shell=False, argüman listesi): komut enjeksiyonu yüzeyi yoktur."""
import os
import subprocess
import sys
import time

TERMINATED_BY_SUPERVISOR = 0xE5E5   # TerminateJobObject çıkış kodu (supervisor kendi isteğini bayrakla ayırır)

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount",
                                                      "OtherOperationCount", "ReadTransferCount",
                                                      "WriteTransferCount", "OtherTransferCount")]

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BASIC_LIMIT), ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _ACCOUNTING(ctypes.Structure):
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]

    _MAX_IDS = 256

    class _PID_LIST(ctypes.Structure):
        _fields_ = [("NumberOfAssignedProcesses", wintypes.DWORD), ("NumberOfProcessIdsInList", wintypes.DWORD),
                    ("ProcessIdList", ctypes.c_size_t * _MAX_IDS)]

    class _MEMSTATUS(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    _JobBasicAccounting, _JobPidList, _JobExtendedLimit = 1, 3, 9
    _KILL_ON_JOB_CLOSE = 0x2000
    _k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                               ctypes.POINTER(wintypes.DWORD)]
    _k32.QueryInformationJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    _k32.IsProcessInJob.restype = wintypes.BOOL
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMSTATUS)]
    _k32.GetConsoleWindow.restype = wintypes.HWND


class ProcError(RuntimeError):
    pass


class _Job:
    """Windows Job Object sarmalayıcısı. close() = kalan tüm üyeleri işletim sistemi sonlandırır (KILL_ON_CLOSE)."""

    def __init__(self):
        h = _k32.CreateJobObjectW(None, None)
        if not h:
            raise ProcError(f"CreateJobObject başarısız (WinError {ctypes.get_last_error()})")
        info = _EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        if not _k32.SetInformationJobObject(h, _JobExtendedLimit, ctypes.byref(info), ctypes.sizeof(info)):
            err = ctypes.get_last_error()
            _k32.CloseHandle(h)
            raise ProcError(f"SetInformationJobObject başarısız (WinError {err})")
        self.h = h

    def assign(self, process_handle: int) -> None:
        if not _k32.AssignProcessToJobObject(self.h, process_handle):
            raise ProcError(f"AssignProcessToJobObject başarısız (WinError {ctypes.get_last_error()})")

    def terminate(self, code: int) -> bool:
        return bool(self.h and _k32.TerminateJobObject(self.h, code))

    def active(self) -> int | None:
        acc = _ACCOUNTING()
        if not self.h or not _k32.QueryInformationJobObject(self.h, _JobBasicAccounting, ctypes.byref(acc),
                                                            ctypes.sizeof(acc), None):
            return None
        return int(acc.ActiveProcesses)

    def pids(self) -> list[int]:
        lst = _PID_LIST()
        if not self.h or not _k32.QueryInformationJobObject(self.h, _JobPidList, ctypes.byref(lst),
                                                            ctypes.sizeof(lst), None):
            return []
        return [int(lst.ProcessIdList[i]) for i in range(min(lst.NumberOfProcessIdsInList, _MAX_IDS))]

    def close(self) -> None:
        if self.h:
            _k32.CloseHandle(self.h)
            self.h = None


def current_process_in_job() -> bool:
    if os.name != "nt":
        return False
    res = wintypes.BOOL(False)
    if not _k32.IsProcessInJob(_k32.GetCurrentProcess(), None, ctypes.byref(res)):
        return False
    return bool(res.value)


def has_console() -> bool:
    if os.name != "nt":
        return sys.stdout is not None
    return bool(_k32.GetConsoleWindow())


class ManagedChild:
    """Supervisor'ın tek dedektör çocuğu ve onun tüm alt ağacı."""

    def __init__(self, popen: subprocess.Popen, job=None):
        self.p, self.job = popen, job
        self.pid = popen.pid
        self.started_mono, self.started_wall = time.monotonic(), time.time()

    # ------------------------------------------------ durum
    def poll(self):
        return self.p.poll()

    def wait(self, timeout: float):
        try:
            return self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def members(self) -> list[int]:
        """Ağaçtaki canlı süreçler (yalnız ölçüm/raporlama; sonlandırma için KULLANILMAZ)."""
        if os.name == "nt":                                  # kapatılmış job: üye yok (POSIX yoluna düşülmez)
            job = self.job
            return job.pids() if job is not None else []
        try:
            import psutil
        except ImportError:                                  # üyeler listelenemez; yalnız lider bilinir
            return [self.pid] if self.p.poll() is None else []
        out = []
        for pr in psutil.process_iter(["pid"]):
            try:
                if os.getpgid(pr.info["pid"]) == self.pid:   # setsid: grup kimliği = lider PID
                    out.append(pr.info["pid"])
            except (OSError, psutil.Error):
                continue
        return out

    def _group_alive(self) -> bool:
        """POSIX: setsid grubumuzda hâlâ süreç var mı (lider ölmüş/toplanmış olsa bile; yetim worker'lar dahil).
        psutil gerektirmez. Grup, son üyesi ölene kadar lider PID'iyle yaşar ve bu kimlik o sürede yeniden
        kullanılamaz. EPERM = grup başka kullanıcıya ait -> bizim değil, dokunulmaz."""
        try:
            os.killpg(self.pid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False
        except OSError:
            return False

    def active_count(self) -> int:
        if os.name == "nt":
            job = self.job
            if job is None:
                return 0
            n = job.active()
            return n if n is not None else len(job.pids())
        n = len(self.members())
        return n if n else int(self._group_alive())

    # ------------------------------------------------ sonlandırma (yalnız sahip olunan ağaç)
    def terminate_tree(self, wait: float = 10.0) -> int:
        """Ağacın kalan tüm üyelerini sonlandırır; sonlandırılmadan önce canlı olan üye sayısını döner."""
        before = self.active_count()
        if os.name == "nt":
            job = self.job
            if before and job is not None:
                job.terminate(TERMINATED_BY_SUPERVISOR)
        elif before and self._group_alive():
            import signal
            try:
                os.killpg(self.pid, signal.SIGKILL)    # yalnız setsid ile açtığımız grup (yetimler dahil)
            except OSError:
                pass
        end = time.monotonic() + wait
        while time.monotonic() < end:
            self.p.poll()                              # POSIX: zombi lideri topla (grup üyesi sayılmasın)
            if not self.active_count():
                break
            time.sleep(0.05)
        self.wait(max(0.1, end - time.monotonic()))
        return before

    def close(self) -> None:
        """Job tanıtıcısını kapatır (KILL_ON_JOB_CLOSE: kalan üye varsa OS sonlandırır — sızıntı olmaz)."""
        if self.job is not None:
            self.job.close()
            self.job = None


def start_child(argv: list[str], *, cwd, env: dict, log_path) -> ManagedChild:
    """Dedektörü başlatır. Windows: konsol varsa yeni süreç grubu (Ctrl+C yalnız supervisor'a gider; dedektör
    durdurma isteği dosyasıyla kapanır), konsol yoksa (pythonw/Görev Zamanlayıcı) CREATE_NO_WINDOW. Ardından Job
    Object ataması; atanamazsa çocuk kendi tanıtıcısıyla sonlandırılır ve hata yükseltilir (fail-closed)."""
    log = open(log_path, "ab")                           # noqa: SIM115 — çocuk devralır, burada kapatılır
    try:
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if has_console() else subprocess.CREATE_NO_WINDOW
            job = _Job()
            try:
                p = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=subprocess.STDOUT, creationflags=flags, close_fds=True)
            except OSError:
                job.close()
                raise
            try:
                job.assign(int(p._handle))               # Popen'in kendi süreç tanıtıcısı (PID değil)
            except ProcError:
                p.kill()                                 # TerminateProcess(handle) — yalnız bu çocuk
                p.wait(10)
                job.close()
                raise
            return ManagedChild(p, job)
        p = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, close_fds=True)
        return ManagedChild(p, None)
    finally:
        log.close()


def restrict_dir(path) -> bool:
    """outbox.restrict_dir ile AYNI kural (yeni klasör yalnız kullanıcı + SYSTEM + Administrators; POSIX 0700).
    Kopya: outbox modülü requests yüklediği için supervisor'ın belleğini ~10 MB artırıyordu. Eşdeğerlik
    tests/test_supervisor_policy.py::test_restrict_dir_matches_outbox_rule ile denetlenir."""
    try:
        if os.name != "nt":
            os.chmod(path, 0o700)
            return True
        sid = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                             timeout=10).stdout.strip().split(",")[-1].strip('"')
        if not sid.startswith("S-1-"):
            return False
        r = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F",
                            "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"], capture_output=True, text=True,
                           timeout=10)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ---------------------------------------------------------------- ölçüm
def available_memory_bytes() -> int | None:
    try:
        import psutil
        return int(psutil.virtual_memory().available)
    except Exception:                                     # noqa: BLE001
        pass
    if os.name == "nt":
        st = _MEMSTATUS()
        st.dwLength = ctypes.sizeof(st)
        if _k32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return int(st.ullAvailPhys)
    return None


def rss_bytes(pids) -> int | None:
    """Verilen süreçlerin RSS toplamı (Windows: working set). psutil yoksa None (ölçülemedi; uydurma yok)."""
    try:
        import psutil
    except ImportError:
        return None
    total = 0
    for pid in pids:
        try:
            total += psutil.Process(pid).memory_info().rss
        except psutil.Error:
            continue
    return total


def self_rss_bytes() -> int | None:
    return rss_bytes([os.getpid()])
