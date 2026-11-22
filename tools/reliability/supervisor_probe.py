"""FAZ 05 supervisor kaynak ölçümü (yalnız ölçüm; üretime dokunmaz, model/GPU yüklemez).

Supervisor'ı CLI olarak AYRI süreçte (üretimdeki gibi) sahte dedektörle (detector/tests/fake_detector.py) çalıştırır ve
dışarıdan psutil ile örnekler:
  steady   : normal çalışmada supervisor RSS / tanıtıcı / thread
  restarts : N ardışık çökme + yeniden başlatmada supervisor büyümesi ve her oturumun artık süreç bırakmaması
  release  : büyük bellekli (ballast) oturum çöktükten sonra belleğin işletim sistemine geri dönmesi
  camera_restart (FAZ 05-B, --camera-restarts N): kamera bazlı ve tüm-dedektör yeniden başlatmanın karşılaştırması
Geçici klasörler kullanılır; üretim .env okunmaz (DETECTOR_ENV_FILE=none, izolasyon denetimi); kamera kilitleri
geçici klasörde (PPE_CAMERA_LOCK_DIR).

    python tools/reliability/supervisor_probe.py [--restarts 150] [--ballast-mb 200] [--out sonuc.json]
    python tools/reliability/supervisor_probe.py --only-camera --camera-restarts 40 --worker-mb 100"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[2]
DET = ROOT / "detector"
sys.path.insert(0, str(DET))
from evaluation.isolation import assert_env_isolated  # noqa: E402


def _sample(p: psutil.Process) -> dict:
    with p.oneshot():
        return {"rss_mb": round(p.memory_info().rss / 2**20, 2), "threads": p.num_threads(),
                "handles": p.num_handles() if os.name == "nt" else p.num_fds()}


def _supervisor_proc(pid: int) -> psutil.Process:
    """Asıl supervisor yorumlayıcısı. Windows venv python.exe bir başlatıcıdır: ölçülmesi gereken süreç onun
    'supervisor.py' çalıştıran çocuğudur (başlatıcının kendisi ~4 MB'tır ve yanıltır)."""
    sp = psutil.Process(pid)
    end = time.monotonic() + 10
    while time.monotonic() < end:
        for c in sp.children():
            try:
                if "supervisor.py" in " ".join(c.cmdline()):
                    return c
            except psutil.Error:
                pass
        time.sleep(0.1)
    return sp


def _tree_rss_mb(sup: psutil.Process) -> float:
    total = 0
    for c in sup.children(recursive=True):
        try:
            total += c.memory_info().rss
        except psutil.Error:
            pass
    return round(total / 2**20, 1)


def _start(tmp: Path, plan: list, extra=()):
    env = {k: v for k, v in os.environ.items()}
    env.update(DETECTOR_ENV_FILE="none", OUTBOX_DIR=str(tmp / "outbox"), FAKE_STATE_DIR=str(tmp / "state"),
               FAKE_PLAN=json.dumps(plan), FAKE_MAX_LIFETIME="900", PYTHONIOENCODING="utf-8")
    assert_env_isolated(env, context="supervisor_probe")
    (tmp / "state").mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp / "run"), "run", "--python",
           sys.executable, "--entry", str(DET / "tests" / "fake_detector.py"), "--min-available-mb", "0",
           "--poll-sec", "0.2", *extra]
    return subprocess.Popen(cmd, cwd=DET, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _stop(tmp: Path, p: subprocess.Popen):
    subprocess.run([sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp / "run"), "stop", "--timeout",
                    "60"], cwd=DET, capture_output=True, timeout=90)
    p.wait(30)


def _status(tmp: Path) -> dict:
    import runstate
    return runstate.read_json(tmp / "run" / "supervisor.status.json", retries=10) or {}


def steady(seconds: float) -> dict:
    with tempfile.TemporaryDirectory(prefix="supprobe-") as t:
        tmp = Path(t)
        p = _start(tmp, [{"cams": ["camA", "camB"]}])
        sp = _supervisor_proc(p.pid)
        time.sleep(5)
        xs = []
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            xs.append(_sample(sp))
            time.sleep(1)
        st = _status(tmp)
        launcher = _sample(psutil.Process(p.pid)) if sp.pid != p.pid else None
        tree = _tree_rss_mb(sp)
        _stop(tmp, p)
    rss = [x["rss_mb"] for x in xs]
    return {"seconds": seconds, "measured": "venv-launcher-child" if launcher else "self",
            "launcher_rss_mb": launcher and launcher["rss_mb"], "fake_detector_tree_rss_mb": tree,
            "rss_mb_median": statistics.median(rss), "rss_mb_max": max(rss),
            "threads_max": max(x["threads"] for x in xs), "handles_max": max(x["handles"] for x in xs),
            "app_state": (st.get("application") or {}).get("state"), "resources": st.get("resources")}


def restarts(n: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="supprobe-") as t:
        tmp = Path(t)
        p = _start(tmp, [{"cams": ["camA"], "crash_after": 0.3}],
                   ["--breaker-failures", "100000", "--backoff-base-sec", "0.1", "--backoff-max-sec", "0.1"])
        sp = _supervisor_proc(p.pid)
        marks, t0 = [], time.monotonic()
        seen = {}
        while True:
            st = _status(tmp)
            starts = (st.get("detector") or {}).get("starts") or 0
            for c in sp.children(recursive=True):
                try:
                    seen.setdefault(c.pid, c.create_time())
                except psutil.Error:
                    pass
            if not marks or starts >= marks[-1]["starts"] + max(1, n // 10):
                marks.append({"starts": starts, **_sample(sp)})
            if starts >= n or time.monotonic() - t0 > 30 * 60:
                break
            time.sleep(0.05)
        _stop(tmp, p)
        events = [json.loads(ln) for ln in (tmp / "run" / "supervisor.events.jsonl").read_text(
            encoding="utf-8").splitlines()]
        exits = [e for e in events if e["event"] == "detector_exit"]
        alive = 0
        for pid, ct in seen.items():
            try:
                alive += psutil.Process(pid).create_time() == ct
            except psutil.Error:
                pass
    warm = next((m for m in marks if m["starts"] >= 10), marks[0])
    return {"restarts": marks[-1]["starts"] - 1, "elapsed_sec": round(time.monotonic() - t0, 1),
            "samples": marks, "rss_growth_mb_after_warmup": round(marks[-1]["rss_mb"] - warm["rss_mb"], 2),
            "handles_growth_after_warmup": marks[-1]["handles"] - warm["handles"],
            "threads_growth_after_warmup": marks[-1]["threads"] - warm["threads"],
            "child_processes_seen": len(seen), "child_processes_still_running": alive,
            "exits_with_leftovers_killed": sum(1 for e in exits if e.get("leftover_processes")),
            "max_leftovers_per_exit": max((e.get("leftover_processes") or 0) for e in exits) if exits else 0}


def release(ballast_mb: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="supprobe-") as t:
        tmp = Path(t)
        avail0 = psutil.virtual_memory().available
        p = _start(tmp, [{"cams": ["camA"], "mem_mb": ballast_mb, "crash_after": 8}, {"cams": ["camA"]}])
        sp = _supervisor_proc(p.pid)
        time.sleep(5)
        tree_during = _tree_rss_mb(sp)
        avail_during = psutil.virtual_memory().available
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and ((_status(tmp).get("detector") or {}).get("starts") or 0) < 2:
            time.sleep(0.2)
        time.sleep(5)
        tree_after = _tree_rss_mb(sp)
        avail_after = psutil.virtual_memory().available
        _stop(tmp, p)
    mb = 2**20
    return {"ballast_mb": ballast_mb, "available_before_mb": round(avail0 / mb), "available_during_mb":
            round(avail_during / mb), "available_after_restart_mb": round(avail_after / mb),
            "detector_tree_rss_during_mb": tree_during, "detector_tree_rss_after_restart_mb": tree_after}


def _runs(flags: list[bool], dt: float) -> list[float]:
    """Ardışık False örnek dizilerinin süreleri (sn)."""
    out, cur = [], 0
    for ok in flags:
        if ok:
            if cur:
                out.append(round(cur * dt, 2))
            cur = 0
        else:
            cur += 1
    return out


def camera_restart(n: int, worker_mb: int, per_camera: bool) -> dict:
    """FAZ 05-B: 2 kamera (işçi başına worker_mb sahte model belleği); camA her başlatmada 2 sn sonra çöker.
    per_camera=True: yalnız camA yeniden başlar; False: FAZ 05 fail-fast (tüm dedektör). Ölçülen: camB kesintisi,
    camA toparlanma süresi, dedektör ağacı RSS (tepe dahil), supervisor RSS büyümesi, kullanılabilir RAM."""
    dt = 0.1
    with tempfile.TemporaryDirectory(prefix="supprobe-") as t:
        tmp = Path(t)
        env_extra = {"CAMERA_RECOVERY_BACKOFF_BASE_SEC": "0.3", "CAMERA_RECOVERY_BACKOFF_MAX_SEC": "0.3",
                     "CAMERA_RECOVERY_BACKOFF_JITTER": "0", "CAMERA_RECOVERY_BREAKER_FAILURES": "100000",
                     "CAMERA_RECOVERY_SYSTEMIC_FAILURES": "0", "CAMERA_RECOVERY_MIN_AVAILABLE_MB": "0",
                     "PPE_CAMERA_LOCK_DIR": str(tmp / "camlocks")}
        os.environ.update(env_extra)
        try:
            p = _start(tmp, [{"watch": "real", "cams": ["camA", "camB"], "worker_mem_mb": worker_mb,
                              "workers": {"camA": [{"worker_exit_after": 2.0}]}}],
                       ["--camera-restart", "1" if per_camera else "0", "--breaker-failures", "100000",
                        "--backoff-base-sec", "0.3", "--backoff-max-sec", "0.3", "--backoff-jitter", "0",
                        "--startup-grace-sec", "1.5", "--status-every-sec", "0.1", "--poll-sec", "0.05"])
        finally:
            for k in env_extra:
                os.environ.pop(k, None)
        sp = _supervisor_proc(p.pid)
        sup0 = None
        a_ok, b_ok, b_pids, tree, avail = [], [], set(), [], []
        t0 = time.monotonic()
        count = 0
        while time.monotonic() - t0 < 20 * 60:
            st = _status(tmp)
            cams = st.get("cameras") or {}
            a, b = cams.get("camA") or {}, cams.get("camB") or {}
            if b.get("health") == "healthy" and sup0 is None:
                sup0 = _sample(sp)                      # ilk sağlıklı an: ölçüm başlar
            if sup0 is not None:
                a_ok.append(a.get("health") == "healthy")
                b_ok.append(b.get("health") == "healthy")
                if b.get("pid"):
                    b_pids.add(b["pid"])
                tree.append(_tree_rss_mb(sp))
                avail.append(psutil.virtual_memory().available >> 20)
            count = ((a.get("recovery") or {}).get("restarts") or 0) if per_camera else \
                ((st.get("detector") or {}).get("restarts") or 0)
            if count >= n:
                break
            time.sleep(dt)
        sup1 = _sample(sp)
        _stop(tmp, p)
    a_down = _runs(a_ok, dt)
    return {"mode": "per_camera" if per_camera else "whole_detector", "camA_restarts": count,
            "worker_ballast_mb": worker_mb, "samples": len(b_ok),
            "camB_unhealthy_fraction": round(1 - sum(b_ok) / max(1, len(b_ok)), 3),
            "camB_distinct_pids": len(b_pids), "camB_outages_sec": _runs(b_ok, dt)[:20],
            "camA_outage_median_sec": statistics.median(a_down) if a_down else None,
            "tree_rss_median_mb": statistics.median(tree) if tree else None, "tree_rss_max_mb": max(tree or [0]),
            "available_min_mb": min(avail or [0]), "supervisor_rss_start_mb": (sup0 or {}).get("rss_mb"),
            "supervisor_rss_end_mb": sup1["rss_mb"], "supervisor_handles_start": (sup0 or {}).get("handles"),
            "supervisor_handles_end": sup1["handles"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--steady-sec", type=float, default=30)
    ap.add_argument("--restarts", type=int, default=150)
    ap.add_argument("--ballast-mb", type=int, default=200)
    ap.add_argument("--camera-restarts", type=int, default=0, help="FAZ 05-B karşılaştırması (0 = atla)")
    ap.add_argument("--worker-mb", type=int, default=100)
    ap.add_argument("--only-camera", action="store_true", help="yalnız FAZ 05-B karşılaştırması")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    res = {"python": sys.version.split()[0], "platform": sys.platform,
           "available_mb_at_start": psutil.virtual_memory().available >> 20}
    if a.camera_restarts > 0:
        need = 2 * a.worker_mb + 400
        if (psutil.virtual_memory().available >> 20) < need:
            res["camera_restart"] = {"skipped": f"kullanılabilir bellek < {need} MB"}
        else:
            res["camera_restart"] = [camera_restart(a.camera_restarts, a.worker_mb, True),
                                     camera_restart(a.camera_restarts, a.worker_mb, False)]
    if a.only_camera:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        if a.out:
            Path(a.out).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        return
    res["steady"] = steady(a.steady_sec)
    res["restarts"] = restarts(a.restarts)
    if a.ballast_mb > 0:
        need = a.ballast_mb + 500
        if (psutil.virtual_memory().available >> 20) < need:
            res["release"] = {"skipped": f"kullanılabilir bellek < {need} MB"}
        else:
            res["release"] = release(a.ballast_mb)
    text = json.dumps(res, ensure_ascii=False, indent=1)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
