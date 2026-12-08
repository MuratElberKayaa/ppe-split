"""FAZ 07-A performans/kaynak toplayıcı (yalnız ölçüm; ürün davranışını değiştirmez, model/GPU yüklemez).

Ne ölçer (her örnek bir JSONL satırı; sınırlı bellek ve sınırlı disk):
  host      toplam/kullanılabilir RAM, sayfa dosyası, sistem CPU, örnek klasörünün diski
  tree      YALNIZ verilen kök PID'in süreç ağacı (supervisor -> dedektör -> kamera işçileri): rol, working set (RSS),
            USS (özel fiziksel bellek; alt sınır) + commit, CPU, thread, tanıtıcı. Süreç kimliği = PID + oluşturulma zamanı (PID yeniden
            kullanılırsa eski sürecin ölçümü yenisine karışmaz). Komut satırı OKUNUR ama KAYDEDİLMEZ (kaynak adresi /
            kimlik bilgisi içerebilir); yalnız rol çıkarılır.
  gpu       nvidia-smi (cihaz geneli: kullanım, bellek, sıcaklık, güç). Yoksa/hatalıysa status=unavailable|error ve
            değerler None — asla 0 gösterilmez. Cihaz geneli VRAM, süreç RSS'i ile KARIŞTIRILMAZ (ayrı alan).
  wsl_vm    'vmmem*' süreçlerinin working set'i (Docker Desktop/WSL2 sanal makinesinin host'taki görünümü). VM içindeki
            container belleği değildir; ayrı kapsamdır.
  cameras   OUTBOX_DIR/*.health.json (perf bloğu) + *.status.json (outbox teslim gecikmesi): BEYAZ LİSTE alanlar.
  self      toplayıcının kendi CPU/RSS'i ve örnek alma süresi (ölçüm maliyeti).

Başka projelerin süreçlerine dokunulmaz: ağaç dışındaki süreçler için yalnız sistem toplamları ve 'vmmem*' adı/bellek
okunur; hiçbir süreç durdurulmaz, sinyal gönderilmez, container'a komut gönderilmez.

  python tools/reliability/perfmon.py watch --root-pid PID --outbox-dir DIR --seconds 60 --out DIR [--interval 2]
  python tools/reliability/perfmon.py summarize DIR/samples.jsonl"""
import argparse
import hashlib
import importlib.metadata as md
import json
import math
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import psutil

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DET = ROOT / "detector"
if str(DET) not in sys.path:
    sys.path.insert(0, str(DET))
import perfstats  # noqa: E402

SCHEMA = "ppe.perf-samples/1"
MiB = 2 ** 20
_CAM_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_HEX_RE = re.compile(r"^[0-9a-f]{6,64}$")
STAGES = ("frame_ms", "source_wait_ms", "preprocess_ms", "inference_ms", "postprocess_ms", "bytetrack_ms",
          "decision_ms", "render_ms", "submit_ms", "event_to_outbox_ms")
DELIVERY = ("persist_ms", "ack_ms", "frame_post_ms", "delivery_live_ms", "delivery_replay_ms")


# ---------------------------------------------------------------- küçük yardımcılar
def num(v, nd: int = 3):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or abs(v) > 1e12:
        return None
    return round(float(v), nd) if isinstance(v, float) else v


def code(v):
    return v if isinstance(v, str) and _CODE_RE.match(v) else None


def utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------- host / GPU / WSL
_SWAP = {"at": -1e9, "used_mb": None}
SWAP_EVERY_SEC = 30.0                                     # Windows'ta swap_memory() ~0.5 sn sürer (PDH): seyrek ölç


def host_snapshot(disk_path=None, clock=time.monotonic) -> dict:
    vm = psutil.virtual_memory()
    out = {"ram_total_mb": round(vm.total / MiB), "ram_available_mb": round(vm.available / MiB),
           "ram_used_pct": vm.percent, "cpu_pct": psutil.cpu_percent(None)}
    now = clock()
    if now - _SWAP["at"] >= SWAP_EVERY_SEC:
        _SWAP["at"] = now
        try:
            _SWAP["used_mb"] = round(psutil.swap_memory().used / MiB)
        except Exception:                                  # noqa: BLE001
            _SWAP["used_mb"] = None
    out["pagefile_used_mb"] = _SWAP["used_mb"]
    if disk_path is not None:
        try:
            du = shutil.disk_usage(disk_path)
            out["disk_free_mb"], out["disk_total_mb"] = round(du.free / MiB), round(du.total / MiB)
        except OSError:
            out["disk_free_mb"] = out["disk_total_mb"] = None
    return out


_GPU_FIELDS = ("name", "utilization.gpu", "memory.used", "memory.total", "temperature.gpu", "power.draw")


def _gpu_val(s: str):
    s = s.strip()
    if s in ("", "[N/A]", "N/A", "[Not Supported]", "Not Supported"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


_NVML = {"state": None, "mod": None, "handles": []}


def _nvml_snapshot() -> dict | None:
    """NVML (nvidia-ml-py 'pynvml'): süreç başlatmadan ~ms. Yoksa None (nvidia-smi'ye düşülür)."""
    if _NVML["state"] is None:
        try:
            import pynvml
            pynvml.nvmlInit()
            _NVML.update(state="ok", mod=pynvml,
                         handles=[pynvml.nvmlDeviceGetHandleByIndex(i) for i in range(pynvml.nvmlDeviceGetCount())])
        except Exception:                                  # noqa: BLE001
            _NVML["state"] = "unavailable"
    if _NVML["state"] != "ok":
        return None
    nv, gpus = _NVML["mod"], []
    for h in _NVML["handles"]:
        g = {"name": None, "util_pct": None, "mem_used_mb": None, "mem_total_mb": None, "temp_c": None,
             "power_w": None, "scope": "device_wide"}
        for key, fn in (("name", lambda: nv.nvmlDeviceGetName(h)),
                        ("util_pct", lambda: float(nv.nvmlDeviceGetUtilizationRates(h).gpu)),
                        ("mem_used_mb", lambda: round(nv.nvmlDeviceGetMemoryInfo(h).used / MiB, 1)),
                        ("mem_total_mb", lambda: round(nv.nvmlDeviceGetMemoryInfo(h).total / MiB, 1)),
                        ("temp_c", lambda: float(nv.nvmlDeviceGetTemperature(h, 0))),
                        ("power_w", lambda: round(nv.nvmlDeviceGetPowerUsage(h) / 1000, 1))):
            try:
                v = fn()
                g[key] = (v.decode() if isinstance(v, bytes) else v) if key == "name" else v
            except Exception:                              # noqa: BLE001 — desteklenmeyen alan None kalır
                pass
        gpus.append(g)
    return {"status": "ok", "reason": None, "source": "nvml", "gpus": gpus} if gpus else None


def gpu_snapshot(runner=subprocess.run, exe: str = "nvidia-smi", use_nvml: bool = True) -> dict:
    """Cihaz geneli NVIDIA ölçümü (önce NVML, yoksa nvidia-smi). Desteklenmeyen alan None; ölçülemezse status ve
    neden (unavailable|error) — değerler asla 0 uydurulmaz."""
    if use_nvml:
        snap = _nvml_snapshot()
        if snap is not None:
            return snap
    try:
        r = runner([exe, "--query-gpu=" + ",".join(_GPU_FIELDS), "--format=csv,noheader,nounits"],
                   capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return {"status": "unavailable", "reason": "nvidia_smi_not_found", "gpus": []}
    except subprocess.TimeoutExpired:
        return {"status": "error", "reason": "nvidia_smi_timeout", "gpus": []}
    except OSError as exc:
        return {"status": "error", "reason": f"nvidia_smi_{type(exc).__name__}", "gpus": []}
    if r.returncode != 0:
        return {"status": "unavailable", "reason": f"nvidia_smi_exit_{r.returncode}", "gpus": []}
    gpus = []
    for line in (r.stdout or "").strip().splitlines():
        parts = line.split(",")
        if len(parts) != len(_GPU_FIELDS):
            continue
        name = parts[0].strip()[:80]
        u, used, total, temp, power = (_gpu_val(x) for x in parts[1:])
        gpus.append({"name": name, "util_pct": u, "mem_used_mb": used, "mem_total_mb": total, "temp_c": temp,
                     "power_w": power, "scope": "device_wide"})
    if not gpus:
        return {"status": "error", "reason": "nvidia_smi_unparsable", "gpus": []}
    return {"status": "ok", "reason": None, "source": "nvidia-smi", "gpus": gpus}


def wsl_vm_snapshot(iter_fn=psutil.process_iter) -> dict:
    """Docker Desktop/WSL2 VM'sinin host'taki working set'i. Önce YALNIZ ad okunur (ucuz); bellek yalnız 'vmmem*'
    süreçlerinden okunur. Başka hiçbir sürecin belleği/komut satırı okunmaz."""
    total, n = 0, 0
    try:
        for p in iter_fn(["name"]):
            name = (p.info.get("name") or "").lower()
            if not name.startswith("vmmem"):
                continue
            try:
                total += p.memory_info().rss
                n += 1
            except psutil.Error:
                continue
    except Exception:                                      # noqa: BLE001
        return {"status": "error", "processes": None, "working_set_mb": None, "scope": "wsl2_vm_host_view"}
    return {"status": "ok" if n else "not_running", "processes": n,
            "working_set_mb": round(total / MiB) if n else None, "scope": "wsl2_vm_host_view"}


# ---------------------------------------------------------------- süreç ağacı
def classify(cmdline: list) -> str:
    """Rol: komut satırından çıkarılır; komut satırının kendisi hiçbir yere yazılmaz."""
    s = " ".join(cmdline or []).replace("\\", "/").lower()
    if "multiprocessing" in s and ("spawn_main" in s or "--multiprocessing-fork" in s):
        return "camera_worker"
    if "supervisor.py" in s:
        return "supervisor"
    if "fake_detector.py" in s or "detector.py" in s or "detector_launcher.py" in s:
        return "detector_main"
    return "other"


def _uss_bytes(proc):
    """USS = sürece özel FİZİKSEL bellek (Windows: private working set). Paylaşımlı sayfaları içermez -> ağaç toplamı
    çift sayım yapmaz (alt sınır). Ölçülemezse None."""
    try:
        return proc.memory_full_info().uss
    except (AttributeError, psutil.Error):
        return None


class ProcTree:
    """Kök PID'in ağacı. Süreç nesneleri (pid, create_time) ile önbelleğe alınır: PID yeniden kullanılırsa yeni kimlik
    yeni nesne demektir (CPU yüzdesi ve rol yeniden hesaplanır). Kök değişebilir (supervisor yeniden başlatıldı)."""

    def __init__(self, root_pid: int | None, ps=psutil):
        self.ps = ps
        self.root_pid = root_pid
        self._cache: dict = {}                             # (pid, ctime) -> (Process, role)
        self.seen: dict = {}                               # kimlik -> {role, first, last}

    def set_root(self, pid: int | None) -> None:
        self.root_pid = pid

    def _members(self):
        if not self.root_pid:
            return None, []
        try:
            root = self.ps.Process(self.root_pid)
            return root, [root] + root.children(recursive=True)
        except self.ps.Error:
            return None, []

    def sample(self, now_wall: float | None = None) -> dict:
        now_wall = time.time() if now_wall is None else now_wall
        root, procs = self._members()
        rows, live = [], set()
        cmd_of = {}
        for p in procs:
            try:
                key = (p.pid, round(p.create_time(), 3))
            except self.ps.Error:
                continue
            ent = self._cache.get(key)
            if ent is None:
                try:
                    cmd = p.cmdline()
                except self.ps.Error:
                    cmd = []
                proc = p
                try:
                    proc.cpu_percent(None)                 # ilk çağrı ölçüm başlatır (değer anlamsız)
                except self.ps.Error:
                    pass
                # komut satırı bellekte de tutulmaz: yalnız rol ve argümanların özeti (başlatıcı eşlemesi için)
                args_digest = hashlib.sha256("\0".join(cmd[1:]).encode("utf-8", "replace")).hexdigest() \
                    if len(cmd) > 1 else None
                ent = self._cache[key] = (proc, classify(cmd), args_digest)
            cmd_of[key] = ent[2]
            live.add(key)
        # Windows venv python.exe bir başlatıcıdır: aynı argümanlarla (argv[0] hariç; exe yolu farklıdır) çalışan
        # çocuğu olan süreç 'launcher'dır.
        parents = {}
        for key in live:
            try:
                parents[key] = self._cache[key][0].ppid()
            except self.ps.Error:
                parents[key] = None
        launcher_pids = {parents[k] for k in live
                         if parents.get(k) and cmd_of.get(k) is not None
                         and any(k2[0] == parents[k] and cmd_of.get(k2) == cmd_of[k] for k2 in live)}
        for key in sorted(live):
            proc, role, _cmd = self._cache[key]
            if key[0] in launcher_pids:
                role = role + "_launcher"
            try:
                with proc.oneshot():
                    mi = proc.memory_info()
                    cpu = proc.cpu_percent(None)
                    th = proc.num_threads()
                    h = proc.num_handles() if hasattr(proc, "num_handles") else proc.num_fds()
                    exe = proc.name() if role == "other" else None
            except self.ps.Error:
                continue
            uss = _uss_bytes(proc)
            commit = getattr(mi, "private", None)          # Windows özel commit: sayfa dosyası karşılığı, fiziksel DEĞİL
            ident = f"{key[0]}:{key[1]}"
            s = self.seen.setdefault(ident, {"role": role, "first": now_wall})
            s["last"], s["role"] = now_wall, role
            rows.append({"id": ident, "pid": key[0], "role": role, "rss_mb": round(mi.rss / MiB, 1),
                         "uss_mb": round(uss / MiB, 1) if uss is not None else None,
                         "commit_mb": round(commit / MiB, 1) if commit is not None else None,
                         "exe": exe if isinstance(exe, str) and _CODE_RE.match(exe) else None,
                         "cpu_pct": round(cpu, 1), "threads": th, "handles": h})
        for key in [k for k in self._cache if k not in live]:   # ölmüş süreçler: önbellekten çıkar (sınırlı)
            self._cache.pop(key, None)
        if len(self.seen) > 4096:                          # uzun koşuda sınırlı kalsın (en eski kimlikler atılır)
            for ident in sorted(self.seen, key=lambda i: self.seen[i]["last"])[:len(self.seen) - 4096]:
                self.seen.pop(ident)
        real = [r for r in rows if not r["role"].endswith("_launcher")]
        by_role: dict = {}
        for r in real:
            b = by_role.setdefault(r["role"], {"count": 0, "rss_mb": 0.0, "uss_mb": 0.0})
            b["count"] += 1
            b["rss_mb"] = round(b["rss_mb"] + r["rss_mb"], 1)
            b["uss_mb"] = round(b["uss_mb"] + (r["uss_mb"] or 0.0), 1)
        uss_known = all(r["uss_mb"] is not None for r in rows)
        commit_known = all(r["commit_mb"] is not None for r in rows)
        return {"root_pid": self.root_pid, "root_alive": root is not None, "processes": rows,
                "totals": {"count": len(rows), "count_excluding_launchers": len(real),
                           # Fiziksel bellek iki sınırla verilir: working set (RSS) toplamı paylaşımlı sayfaları
                           # (torch/CUDA/OpenCV DLL'leri) her süreçte yeniden sayar -> ÜST SINIR; USS toplamı paylaşımlı
                           # sayfaları hiç saymaz -> ALT SINIR. Gerçek ağaç belleği bu ikisinin arasındadır.
                           "rss_sum_mb_upper_bound": round(sum(r["rss_mb"] for r in rows), 1),
                           "uss_sum_mb_lower_bound": round(sum(r["uss_mb"] or 0 for r in rows), 1)
                           if uss_known else None,
                           "commit_sum_mb": round(sum(r["commit_mb"] or 0 for r in rows), 1) if commit_known else None,
                           "cpu_sum_pct": round(sum(r["cpu_pct"] for r in rows), 1),
                           "threads": sum(r["threads"] for r in rows), "handles": sum(r["handles"] for r in rows)},
                "by_role": by_role}


# ---------------------------------------------------------------- kamera dosyaları (beyaz liste)
def _summary(d) -> dict | None:
    if not isinstance(d, dict):
        return None
    return {k: num(d.get(k)) for k in ("n", "p50", "p95", "p99", "max")}


HIST_STAGES = ("frame_ms", "inference_ms", "preprocess_ms", "event_to_outbox_ms")   # telemetry.CameraTelemetry ile aynı


def _hist(d, n_buckets: int) -> dict | None:
    """Birikimli histogram (beyaz liste): şema ve kova sayısı tutmalı, sayaçlar negatif olmayan tamsayı."""
    if not isinstance(d, dict) or d.get("schema") != perfstats.HIST_SCHEMA:
        return None
    c = d.get("counts")
    if not isinstance(c, list) or len(c) != n_buckets or \
            not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in c):
        return None
    return {"counts": list(c), "max": num(d.get("max"))}


def _hists(h) -> dict | None:
    if not isinstance(h, dict) or [num(e) for e in (h.get("edges_ms") or [])] != list(perfstats.HIST_EDGES_MS):
        return None                                      # farklı kova sınırı: karşılaştırılamaz -> alınmaz
    n = len(perfstats.HIST_EDGES_MS) + 1
    out = {k: _hist(h.get(k), n) for k in HIST_STAGES}
    return {k: v for k, v in out.items() if v is not None} or None


ACCOUNTING = ("source_frames_observed", "frames_decoded", "frames_retrieved", "stride_skips", "queue_overflow_drops",
              "stale_drops", "submitted_to_inference", "processed_ok", "decode_failures", "upstream_drops",
              "backpressure_sec")
EVENT_TYPES = ("start", "end", "ongoing")              # telemetry counters events_<tür>: ÜRETİLEN (outbox'a yazılmadan önce)


def camera_from_health(h: dict, file_age_sec: float | None) -> dict | None:
    cid = h.get("camera_id")
    if not isinstance(cid, str) or not _CAM_RE.match(cid):
        return None
    perf = h.get("perf") if isinstance(h.get("perf"), dict) else {}
    fps = perf.get("fps") if isinstance(perf.get("fps"), dict) else {}
    fr = perf.get("frames") if isinstance(perf.get("frames"), dict) else {}
    q = perf.get("queue") if isinstance(perf.get("queue"), dict) else {}
    lat = perf.get("latency_ms") if isinstance(perf.get("latency_ms"), dict) else {}
    lag = perf.get("lag_sec") if isinstance(perf.get("lag_sec"), dict) else {}
    res = h.get("resources") if isinstance(h.get("resources"), dict) else {}
    acc = perf.get("accounting") if isinstance(perf.get("accounting"), dict) else {}
    fr2 = perf.get("freshness") if isinstance(perf.get("freshness"), dict) else {}
    win = fr2.get("window") if isinstance(fr2.get("window"), dict) else {}
    inst = perf.get("instance_id")
    cnt = h.get("counters") if isinstance(h.get("counters"), dict) else {}
    return {"camera_id": cid, "pid": num(h.get("pid")), "state": code(h.get("state")),
            "events_produced": {k: num(cnt.get(f"events_{k}")) for k in EVENT_TYPES},
            "file_age_sec": num(file_age_sec, 2),
            "instance_id": inst if isinstance(inst, str) and _HEX_RE.match(inst) else None,
            "origin": code(perf.get("origin")), "profile": code(perf.get("profile")),
            "fps": {k: num(fps.get(k)) for k in ("processed_window", "frames_in_window", "processed_1s",
                                                 "source_nominal", "vid_stride", "expected_processed",
                                                 "input_consumed_est")},
            "frames": {k: num(fr.get(k)) for k in ("processed", "source_consumed_est", "skipped_stride",
                                                   "dropped_load", "no_signal_frames", "source_lost",
                                                   "reconnect_attempts", "source_open_failures")},
            "dropped_load_basis": code(fr.get("dropped_load_basis")),
            "queue": {"mode": code(q.get("mode")), "capacity": num(q.get("capacity")),
                      "depth": _summary(q.get("depth")), "depth_max": num(q.get("depth_max"))},
            "latency_ms": {k: _summary(lat.get(k)) for k in STAGES if isinstance(lat.get(k), dict)},
            "latency_hist_ms": _hists(perf.get("latency_hist_ms")),
            "lag_sec": {"current": num(lag.get("current")), **(_summary(lag) or {}), "basis": code(lag.get("basis"))},
            "flags": [f for f in (h.get("flags") or []) if code(f)][:16] if isinstance(h.get("flags"), list) else [],
            # FAZ 07-A.1: kare muhasebesi + tazelik (beyaz liste; yalnız sayılar ve sabit sözlük)
            "accounting": {"basis": code(acc.get("basis")),
                           **{k: num(acc.get(k)) for k in ACCOUNTING}},
            "freshness": {"effective": code(fr2.get("effective")), "reason": code(fr2.get("reason")),
                          "current_age_sec": num(fr2.get("current_age_sec")),
                          "age_at_result_sec": _summary(fr2.get("age_at_result_sec")),
                          "late_results": num(fr2.get("late_results")),
                          "discontinuities": num(fr2.get("discontinuities")),
                          "max_gap_sec": num(fr2.get("max_gap_sec")), "drop_ratio_window": num(win.get("ratio"))},
            "resources": {"rss_mb": num(res.get("rss_mb")), "cpu_percent": num(res.get("cpu_percent")),
                          "torch_reserved_mb": num(res.get("torch_reserved_mb")),
                          "gpu_status": code(res.get("gpu_status"))}}


def delivery_from_status(s: dict) -> dict:
    lat = s.get("latency") if isinstance(s.get("latency"), dict) else {}
    return {"state": code(s.get("state")), "pending": num(s.get("pending_count")),
            "oldest_pending_age_sec": num(s.get("oldest_pending_age_sec")),
            "dead": num(s.get("dead_letter_count")), "quarantine": num(s.get("quarantine_count")),
            "events_sent": num(s.get("events_sent")), "replayed": num(s.get("replay_success_count")),
            "wal_bytes": num(s.get("wal_bytes")), "db_bytes": num(s.get("db_bytes")),
            "latency_ms": {k: _summary(lat.get(k)) for k in DELIVERY if isinstance(lat.get(k), dict)},
            "clock_anomalies": num(lat.get("clock_anomalies"))}


def read_cameras(outbox_dir: Path | None, now_wall: float | None = None) -> tuple[dict, int]:
    if outbox_dir is None or not Path(outbox_dir).is_dir():
        return {}, 0
    now_wall = time.time() if now_wall is None else now_wall
    cams, errors = {}, 0
    for f in sorted(Path(outbox_dir).glob("*.health.json")):
        try:
            age = now_wall - f.stat().st_mtime
            h = json.loads(f.read_text(encoding="utf-8"))
            c = camera_from_health(h, age) if isinstance(h, dict) else None
        except (OSError, ValueError):
            errors += 1
            continue
        if c is None:
            errors += 1
            continue
        cams[c["camera_id"]] = c
    for f in sorted(Path(outbox_dir).glob("*.status.json")):
        try:
            s = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            errors += 1
            continue
        cid = s.get("camera_id") if isinstance(s, dict) else None
        if isinstance(cid, str) and _CAM_RE.match(cid):
            cams.setdefault(cid, {"camera_id": cid})["delivery"] = delivery_from_status(s)
        else:
            errors += 1
    return cams, errors


# ---------------------------------------------------------------- sınırlı JSONL
class BoundedJsonl:
    """Satır başına bir JSON. Dosya max_bytes'ı aşarsa döndürülür (en fazla 'keep' eski dosya); disk boşluğu
    min_free_bytes altına inerse yazım ASKIYA alınır (veri kaybı görünür: dropped sayacı + status). Her satır anında
    flush edilir; fsync_every satırda bir fsync."""

    def __init__(self, path: Path, *, max_bytes: int = 50 * MiB, keep: int = 2, min_free_bytes: int = 1024 * MiB,
                 fsync_every: int = 10, free_probe=None):
        self.path = Path(path)
        self.max_bytes, self.keep, self.min_free = max_bytes, keep, min_free_bytes
        self.fsync_every = max(1, fsync_every)
        self.free_probe = free_probe or (lambda p: shutil.disk_usage(p).free)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "a", encoding="utf-8", newline="\n")
        self.stats = {"written": 0, "dropped": 0, "rotations": 0, "status": "ok", "errors": 0}

    def _rotate(self) -> None:
        self.f.close()
        for i in range(self.keep, 0, -1):
            src = self.path if i == 1 else self.path.with_name(f"{self.path.name}.{i - 1}")
            dst = self.path.with_name(f"{self.path.name}.{i}")
            if src.exists():
                os.replace(src, dst)
        self.f = open(self.path, "a", encoding="utf-8", newline="\n")
        self.stats["rotations"] += 1

    def write(self, rec: dict) -> bool:
        try:
            free = self.free_probe(self.path.parent)
        except OSError:
            free = None
        if free is not None and free < self.min_free:
            self.stats["dropped"] += 1
            self.stats["status"] = "suspended_disk_low"
            return False
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
        try:
            if self.f.tell() + len(line.encode("utf-8")) > self.max_bytes and self.f.tell() > 0:
                self._rotate()
            self.f.write(line)
            self.f.flush()
            self.stats["written"] += 1
            if self.stats["written"] % self.fsync_every == 0:
                os.fsync(self.f.fileno())
        except OSError:
            self.stats["errors"] += 1
            self.stats["dropped"] += 1
            self.stats["status"] = "write_error"
            return False
        self.stats["status"] = "ok"
        return True

    def close(self) -> None:
        try:
            self.f.flush()
            os.fsync(self.f.fileno())
        except (OSError, ValueError):
            pass
        self.f.close()


def read_jsonl(path: Path) -> tuple[list, int]:
    """Bozuk/yarım satırlar atlanır ve sayılır; diğer satırlar etkilenmez."""
    rows, bad = [], 0
    p = Path(path)
    if not p.exists():
        return rows, 0
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if isinstance(r, dict):
                rows.append(r)
            else:
                bad += 1
    return rows, bad


# ---------------------------------------------------------------- kaynak kimliği
def file_sha256(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _git(*args) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=20)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def provenance(*, profile: str, cameras=(), model_path: Path | None = None, extra: dict | None = None) -> dict:
    """Kaynak kod / model / ortam kimliği. Kamera ADRESİ yok (yalnız kimlik). Değişmiş dosya ADLARI yok (sayı)."""
    vers = {}
    for p in ("ultralytics", "torch", "opencv-python", "numpy", "psutil"):
        try:
            vers[p] = md.version(p)
        except md.PackageNotFoundError:
            vers[p] = None
    dirty = _git("status", "--porcelain", "--untracked-files=no")
    gpu = gpu_snapshot()
    vm = psutil.virtual_memory()
    out = {"profile": code(profile) or "unknown",
           "git": {"commit": _git("rev-parse", "HEAD"), "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
                   "modified_tracked_files": len(dirty.splitlines()) if dirty else 0 if dirty is not None else None},
           "python": platform.python_version(), "packages": vers,
           "host": {"os": f"{platform.system()} {platform.release()} {platform.version()}",
                    "cpu_logical": psutil.cpu_count(), "cpu_physical": psutil.cpu_count(logical=False),
                    "ram_total_mb": round(vm.total / MiB), "gpus": [g["name"] for g in gpu.get("gpus", [])],
                    "gpu_status": gpu["status"]},
           "cameras": [c for c in cameras if isinstance(c, str) and _CAM_RE.match(c)]}
    if model_path is not None:
        mp = Path(model_path)
        out["model"] = {"file": mp.name, "sha256": file_sha256(mp) if mp.is_file() else None,
                        "bytes": mp.stat().st_size if mp.is_file() else None}
    if extra:
        out.update(extra)
    return out


# ---------------------------------------------------------------- toplayıcı
class Collector(threading.Thread):
    """Sabit aralıkla örnekler; bellekte yalnız son 'ring' örnek tutulur (sınırlı), tümü JSONL'e yazılır."""

    def __init__(self, out_dir: Path, *, root_pid=None, outbox_dir=None, interval: float = 2.0, ring: int = 256,
                 run_id: str | None = None, prov: dict | None = None, max_bytes: int = 50 * MiB,
                 min_free_bytes: int = 1024 * MiB, gpu_every: int = 5, gpu_fn=gpu_snapshot, wsl_fn=wsl_vm_snapshot):
        super().__init__(daemon=True, name="perfmon")
        self.out_dir = Path(out_dir)
        self.run_id = run_id or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(4)
        self.tree = ProcTree(root_pid)
        self.outbox_dir = Path(outbox_dir) if outbox_dir else None
        self.interval, self.gpu_every = float(interval), max(1, int(gpu_every))
        self.gpu_fn, self.wsl_fn = gpu_fn, wsl_fn
        self.ring = deque(maxlen=max(1, ring))
        self.writer = BoundedJsonl(self.out_dir / "samples.jsonl", max_bytes=max_bytes, min_free_bytes=min_free_bytes)
        self.seq = 0
        self._halt = threading.Event()
        self.me = psutil.Process()
        self.me.cpu_percent(None)
        self._gpu_last = None
        self.writer.write({"type": "run_start", "schema": SCHEMA, "run_id": self.run_id, "ts": utc(),
                           "interval_sec": self.interval, "provenance": prov or {}})

    def set_root(self, pid) -> None:
        self.tree.set_root(pid)

    def sample(self) -> dict:
        t0 = time.perf_counter()
        now_wall = time.time()
        rec = {"type": "sample", "run_id": self.run_id, "seq": self.seq, "ts": utc(), "mono": round(time.monotonic(), 3),
               "host": host_snapshot(self.out_dir), "tree": self.tree.sample(now_wall)}
        if self.seq % self.gpu_every == 0 or self._gpu_last is None:
            self._gpu_last = self.gpu_fn()
        rec["gpu"] = self._gpu_last
        rec["wsl_vm"] = self.wsl_fn()
        rec["cameras"], rec["camera_read_errors"] = read_cameras(self.outbox_dir, now_wall)
        try:
            with self.me.oneshot():
                rec["self"] = {"cpu_pct": round(self.me.cpu_percent(None), 1),
                               "rss_mb": round(self.me.memory_info().rss / MiB, 1)}
        except psutil.Error:
            rec["self"] = {}
        rec["self"]["sample_ms"] = round((time.perf_counter() - t0) * 1e3, 2)
        rec["self"]["writer"] = dict(self.writer.stats)
        self.seq += 1
        return rec

    def run(self) -> None:
        while not self._halt.is_set():
            t = time.monotonic()
            try:
                rec = self.sample()
            except Exception as exc:                       # noqa: BLE001 — toplayıcı ölmesin
                rec = {"type": "sample_error", "run_id": self.run_id, "seq": self.seq, "ts": utc(),
                       "error": type(exc).__name__}
                self.seq += 1
            self.ring.append(rec)
            self.writer.write(rec)
            self._halt.wait(max(0.0, self.interval - (time.monotonic() - t)))

    def stop(self, extra: dict | None = None) -> None:
        self._halt.set()
        self.join(self.interval * 3 + 10)
        self.writer.write({"type": "run_end", "run_id": self.run_id, "ts": utc(), "samples": self.seq,
                           "writer": dict(self.writer.stats), **(extra or {})})
        self.writer.close()


# ---------------------------------------------------------------- özet
def _pcts(vals, ps=(50, 95)) -> dict:
    return perfstats.summarize(vals, ps)


SLOPE_MIN_WINDOW_SEC = 600.0


def _slope_per_hour(xs, ys):
    pts = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pts) < 3:
        return None
    mx = sum(p[0] for p in pts) / len(pts)
    my = sum(p[1] for p in pts) / len(pts)
    den = sum((p[0] - mx) ** 2 for p in pts)
    return round(sum((p[0] - mx) * (p[1] - my) for p in pts) / den * 3600, 3) if den else None


def summarize(rows: list, warmup_sec: float = 0.0) -> dict:
    """Kamera başına süreç örneği (instance) ayrı seridir: sayaç farkları yalnız AYNI örnek içinde alınır; yeniden
    başlatılan işçinin sıfırlanmış sayacı eksi fark üretmez. FPS: 'connected' ve taze örneklerdeki pencere FPS'i."""
    samples = [r for r in rows if r.get("type") == "sample"]
    if not samples:
        return {"samples": 0}
    t0 = samples[0]["mono"]
    use = [r for r in samples if r["mono"] - t0 >= warmup_sec]
    xs = [r["mono"] - t0 for r in use]
    out = {"samples": len(samples), "used_samples": len(use), "warmup_sec": warmup_sec,
           "window_sec": round(xs[-1] - xs[0], 1) if xs else 0.0,
           "sample_errors": sum(1 for r in rows if r.get("type") == "sample_error")}
    host = [r.get("host") or {} for r in use]
    out["host"] = {"ram_available_mb": _pcts([h.get("ram_available_mb") for h in host], (50,)) |
                   {"min": min((h["ram_available_mb"] for h in host if h.get("ram_available_mb") is not None),
                               default=None)},
                   "cpu_pct": _pcts([h.get("cpu_pct") for h in host])}
    tot = [(r.get("tree") or {}).get("totals") or {} for r in use]
    long_enough = out["window_sec"] >= SLOPE_MIN_WINDOW_SEC   # kısa pencerede saatlik eğim anlamsızdır: hesaplanmaz
    out["tree"] = {k: {**_pcts([t.get(k) for t in tot]),
                       "slope_per_hour": _slope_per_hour(xs, [t.get(k) for t in tot]) if long_enough else None}
                   for k in ("uss_sum_mb_lower_bound", "rss_sum_mb_upper_bound", "commit_sum_mb", "cpu_sum_pct",
                             "handles", "threads")}
    out["slope_note"] = None if long_enough else f"pencere < {SLOPE_MIN_WINDOW_SEC:.0f} sn: eğim hesaplanmadı"
    roles = {}
    for r in use:
        for role, b in ((r.get("tree") or {}).get("by_role") or {}).items():
            roles.setdefault(role, []).append(b)
    out["by_role"] = {role: {"count_max": max(b["count"] for b in bs), "uss_mb": _pcts([b.get("uss_mb") for b in bs]),
                             "rss_mb": _pcts([b["rss_mb"] for b in bs])} for role, bs in roles.items()}
    others = sorted({p.get("exe") for r in use for p in (r.get("tree") or {}).get("processes") or []
                     if p.get("role") == "other" and p.get("exe")})
    out["other_process_names"] = others
    idents = {}
    for r in samples:
        for p in (r.get("tree") or {}).get("processes") or []:
            idents.setdefault(p["role"], set()).add(p["id"])
    out["process_identities"] = {role: len(ids) for role, ids in idents.items()}
    gpus = [r.get("gpu") or {} for r in use]
    st = sorted({g.get("status") for g in gpus if g.get("status")})
    gl = [g["gpus"][0] for g in gpus if g.get("status") == "ok" and g.get("gpus")]
    out["gpu"] = {"statuses": st, "reason": next((g.get("reason") for g in gpus if g.get("reason")), None),
                  "util_pct": _pcts([g.get("util_pct") for g in gl]) if gl else None,
                  "mem_used_mb": _pcts([g.get("mem_used_mb") for g in gl]) if gl else None,
                  "temp_c_max": max((g["temp_c"] for g in gl if g.get("temp_c") is not None), default=None)}
    wsl = [r.get("wsl_vm") or {} for r in use]
    out["wsl_vm_working_set_mb"] = _pcts([w.get("working_set_mb") for w in wsl])
    selfs = [r.get("self") or {} for r in use]
    out["collector_self"] = {"cpu_pct": _pcts([s.get("cpu_pct") for s in selfs]),
                             "rss_mb_max": max((s["rss_mb"] for s in selfs if s.get("rss_mb") is not None), default=None),
                             "sample_ms": _pcts([s.get("sample_ms") for s in selfs]),
                             "writer_last": (selfs[-1] if selfs else {}).get("writer")}
    out["camera_read_errors"] = sum(r.get("camera_read_errors") or 0 for r in samples)
    out["cameras"] = _cameras(use)
    return out


def _cameras(use: list) -> dict:
    series: dict = {}
    for r in use:
        for cid, c in (r.get("cameras") or {}).items():
            inst = c.get("instance_id") or "unknown"
            series.setdefault(cid, {}).setdefault(inst, []).append((r["mono"], c))
    out = {}
    for cid, insts in series.items():
        per = {}
        for inst, pts in insts.items():
            ok = [c for _, c in pts if c.get("state") == "connected" and (c.get("file_age_sec") or 0) < 15]
            fps = [(c.get("fps") or {}).get("processed_window") for c in ok]
            first, last = pts[0][1], pts[-1][1]
            fr0, fr1 = first.get("frames") or {}, last.get("frames") or {}
            deltas = {k: (fr1[k] - fr0[k]) if isinstance(fr0.get(k), (int, float)) and isinstance(fr1.get(k), (int, float))
                      else None for k in ("processed", "source_consumed_est", "skipped_stride", "no_signal_frames",
                                          "reconnect_attempts")}
            if any(v is not None and v < 0 for v in deltas.values()):
                deltas = {k: None for k in deltas}         # aynı örnekte sayaç azalamaz: güvenilmez -> ölçülemedi
            lagv = [(c.get("lag_sec") or {}).get("current") for c in ok]
            per[inst] = {"samples": len(pts), "connected_samples": len(ok), "origin": last.get("origin"),
                         "profile": last.get("profile"), "pid": last.get("pid"),
                         "fps_window": _pcts(fps, (50,)) | {"p05": _p05(fps)},
                         "expected_fps": (last.get("fps") or {}).get("expected_processed"),
                         "frames_delta": deltas, "frames_last": fr1,
                         "lag_sec": {"last": lagv[-1] if lagv else None, "max": max((v for v in lagv if v is not None),
                                                                                    default=None),
                                     **_pcts(lagv, (50, 95)),
                                     "slope_per_hour": _slope_per_hour([m for m, c in pts if c in ok], lagv),
                                     "basis": (last.get("lag_sec") or {}).get("basis")},
                         "latency_ms_last_window": last.get("latency_ms"),
                         "latency_ms_run": run_latency(first.get("latency_hist_ms"), last.get("latency_hist_ms")),
                         "queue": last.get("queue"),
                         "flags_seen": sorted({f for _, c in pts for f in (c.get("flags") or [])}),
                         "delivery_last": last.get("delivery"),
                         # süreç ömrü sayaçları azalmaz: örneklerin en büyüğü (son örnek eksik/bozuksa da güvenli)
                         "events_produced_last": {k: max((v for v in (((c.get("events_produced") or {}).get(k))
                                                                      for _, c in pts) if isinstance(v, (int, float))),
                                                         default=None) for k in EVENT_TYPES},
                         "accounting_last": last.get("accounting"), "freshness_last": last.get("freshness"),
                         "worker_rss_mb": _pcts([(c.get("resources") or {}).get("rss_mb") for _, c in pts])}
        out[cid] = {"instances": len(per), "restarts_observed": max(0, len(per) - 1), "by_instance": per}
    return out


RUN_THRESHOLDS_MS = (30, 45, 80, 100, 250, 500)        # plan S2/S9 eşikleri; hepsi kova sınırı -> oran kesin


def run_latency(h0, h1) -> dict | None:
    """Tüm koşu gecikmesi: aynı süreç örneğinin ilk (ısınma sonrası) ve son birikimli histogram farkı. Isınma
    içindeki kareler ilk örnekte zaten sayıldığından dışarıda kalır. Yüzdelik = kova aralığı (alt, üst]; eşik aşım
    oranı kesin. Sayaç azalmışsa (beklenmez) None."""
    if not isinstance(h1, dict):
        return None
    h0 = h0 if isinstance(h0, dict) else {}
    out = {}
    for k, v in h1.items():
        c1 = v.get("counts") or []
        c0 = (h0.get(k) or {}).get("counts") or [0] * len(c1)
        if len(c0) != len(c1):
            continue
        d = [b - a for a, b in zip(c0, c1)]
        if any(x < 0 for x in d):
            continue
        n = sum(d)
        q = {p: perfstats.hist_quantile_bounds(d, p) for p in (50, 95, 99)}
        out[k] = {"n": n, **{f"p{p}_bucket_ms": list(b) if b else None for p, b in q.items()},
                  "p95_le": q[95][1] if q[95] else None, "p99_le": q[99][1] if q[99] else None,
                  "share_above": {str(x): (round(s, 5) if (s := perfstats.hist_share_above(d, x)) is not None else None)
                                  for x in RUN_THRESHOLDS_MS},
                  "max_since_process_start": v.get("max"), "counts": d, "basis": "cumulative_histogram_delta"}
    return out or None


def _p05(vals):
    xs = sorted(v for v in vals if isinstance(v, (int, float)))
    return round(perfstats.quantile(xs, 5), 3) if len(xs) >= 20 else None


# ---------------------------------------------------------------- CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("watch")
    w.add_argument("--root-pid", type=int, default=None)
    w.add_argument("--outbox-dir", type=Path, default=None)
    w.add_argument("--seconds", type=float, required=True)
    w.add_argument("--interval", type=float, default=2.0)
    w.add_argument("--out", type=Path, required=True)
    w.add_argument("--profile", default="watch")
    s = sub.add_parser("summarize")
    s.add_argument("path", type=Path)
    s.add_argument("--warmup-sec", type=float, default=0.0)
    a = ap.parse_args(argv)
    if a.cmd == "summarize":
        rows, bad = read_jsonl(a.path)
        print(json.dumps({"corrupt_lines": bad, **summarize(rows, a.warmup_sec)}, ensure_ascii=False, indent=1))
        return 0
    col = Collector(a.out, root_pid=a.root_pid, outbox_dir=a.outbox_dir, interval=a.interval,
                    prov=provenance(profile=a.profile))
    col.start()
    try:
        time.sleep(a.seconds)
    except KeyboardInterrupt:
        pass
    col.stop()
    rows, bad = read_jsonl(a.out / "samples.jsonl")
    summ = {"run_id": col.run_id, "corrupt_lines": bad, **summarize(rows)}
    (a.out / "summary.json").write_text(json.dumps(summ, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: summ[k] for k in ("run_id", "samples", "corrupt_lines")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
