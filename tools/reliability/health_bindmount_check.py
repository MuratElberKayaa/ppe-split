"""FAZ 06-A uçtan uca aktarım doğrulaması: Windows host'ta GERÇEK supervisor (sahte dedektör, model yok) dışa aktarım
klasörünü oluşturur (yalnız kullanıcı ACL'i) -> Docker Desktop bind mount (SALT OKUNUR) -> Linux container'da GERÇEK
dashboard/camhealth.SupervisorFeed. Container: ağ yok, salt okunur kök, uid 10001, 128 MB, tüm yetenekler düşük.

    python tools/reliability/health_bindmount_check.py [--image ppe-dashboard:faz9-rel]

Senaryo: (1) container dosyayı okuyabiliyor ve veri 'fresh' + kameralar 'healthy'; (2) supervisor ÖLDÜRÜLÜR (temizlik
şansı yok, dosyada son durum 'healthy' kalır) -> container 'stale' görmeli, süre ölçülür; (3) yeni supervisor örneği ->
önce doğrulanmamış, sonra 'fresh'; (4) container dışa aktarım klasörüne YAZAMAZ. Çıktı: JSON. Yalnız kendi geçici
klasörünü ve 'ppe-obs-bindcheck' adlı container'ı kullanır/siler; başka container'a dokunmaz."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DET = ROOT / "detector"
NAME = "ppe-obs-bindcheck"
PROBE = r'''
import json, sys, time
sys.path.insert(0, "/app")
import camhealth as ch
f = ch.SupervisorFeed("/run/ppe-supervisor/supervisor.health.json", stale_sec=float(sys.argv[1]), poll_sec=0.25)
try:
    open("/run/ppe-supervisor/yazma-denemesi", "w").write("x"); writable = True
except OSError:
    writable = False
last, t0 = None, time.monotonic()
while time.monotonic() - t0 < 240:
    f.poll_once()
    v = f.view()
    cams = {k: c["health"] for k, c in ((v["doc"] or {}).get("cameras") or {}).items()}
    key = (v["freshness"], v["instance_id"], v["confirmed"], tuple(sorted(cams.items())))
    if key != last:
        last = key
        print(json.dumps({"t": round(time.monotonic() - t0, 2), "freshness": v["freshness"], "instance": v["instance_id"],
                          "confirmed": v["confirmed"], "cams": cams, "writable": writable,
                          "read_errors": v["stats"]["read_errors"]}), flush=True)
    time.sleep(0.25)
'''


def sh(*a, **kw):
    return subprocess.run(list(a), capture_output=True, text=True, **kw)


def start_sup(tmp: Path, exp: Path, env: dict) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp / "run"), "--export-dir",
                             str(exp), "run", "--python", sys.executable, "--entry",
                             str(DET / "tests" / "fake_detector.py"), "--min-available-mb", "0"],
                            cwd=DET, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="ppe-dashboard:faz9-rel")
    ap.add_argument("--stale-sec", type=float, default=15.0)
    a = ap.parse_args(argv)
    import psutil
    sh("docker", "rm", "-f", NAME)
    with tempfile.TemporaryDirectory(prefix="ppe-bindcheck-") as d:
        tmp = Path(d)
        (tmp / "state").mkdir()
        exp = tmp / "run" / "export"
        env = dict(os.environ, FAKE_STATE_DIR=str(tmp / "state"), OUTBOX_DIR=str(tmp / "outbox"), FAKE_MAX_LIFETIME="200",
                   FAKE_PLAN=json.dumps([{"cams": ["camA", "camB"]}]), DETECTOR_ENV_FILE="none",
                   PPE_CAMERA_LOCK_DIR=str(tmp / "locks"))
        p1 = start_sup(tmp, exp, env)
        for _ in range(100):                                   # supervisor klasörü oluşturup ilk dosyayı yazsın
            if (exp / "supervisor.health.json").exists():
                break
            time.sleep(0.2)
        acl = sh("icacls", str(exp)).stdout if os.name == "nt" else ""
        c = subprocess.Popen(["docker", "run", "--rm", "--name", NAME, "--network", "none", "--read-only",
                              "--memory", "128m", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
                              "--user", "10001", "-v", f"{ROOT / 'dashboard'}:/app:ro",
                              "-v", f"{exp}:/run/ppe-supervisor:ro", a.image, "python", "-c", PROBE, str(a.stale_sec)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        events, marks = [], {}

        def read_until(pred, timeout):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                line = c.stdout.readline()
                if not line:
                    break
                ev = json.loads(line)
                ev["host_t"] = round(time.monotonic(), 2)
                events.append(ev)
                if pred(ev):
                    return ev
            return None
        ok_fresh = read_until(lambda e: e["freshness"] == "fresh" and e["cams"].get("camA") == "healthy", 60)
        time.sleep(3)
        tree = psutil.Process(p1.pid).children(recursive=True)
        marks["kill"] = round(time.monotonic(), 2)
        p1.kill()                                              # temizlik yok: dosya 'healthy' kalır
        p1.wait(10)
        last_file = json.loads((exp / "supervisor.health.json").read_text(encoding="utf-8"))
        stale = read_until(lambda e: e["freshness"] == "stale", a.stale_sec + 20)
        p2 = start_sup(tmp, exp, env)
        unconfirmed = read_until(lambda e: e["instance"] != (ok_fresh or {}).get("instance"), 40)
        fresh2 = read_until(lambda e: e["freshness"] == "fresh" and e["confirmed"], 40)
        (tmp / "run" / "supervisor.stop").write_text("x")
        try:
            p2.wait(60)
        except subprocess.TimeoutExpired:
            p2.kill()
        sh("docker", "rm", "-f", NAME)
        err = c.stderr.read()[-400:] if c.poll() is not None else ""
        alive = [x for x in tree if x.is_running()]
        res = {
            "container_reads_file": bool(ok_fresh), "first_fresh_healthy": ok_fresh,
            "container_can_write_export_dir": (ok_fresh or {}).get("writable"),
            "killed_file_still_says_healthy": last_file["cameras"].get("camA", {}).get("health") == "healthy",
            "stale_detected": bool(stale),
            "stale_detect_sec_after_kill": round(stale["host_t"] - marks["kill"], 2) if stale else None,
            "stale_limit_sec": a.stale_sec,
            "new_instance_first_seen_unconfirmed": bool(unconfirmed) and not unconfirmed["confirmed"]
            and unconfirmed["freshness"] != "fresh",
            "new_instance_fresh_after_confirmation": bool(fresh2),
            "read_errors_total": events[-1]["read_errors"] if events else None,
            "detector_tree_left_alive": len(alive),
            "export_dir_acl_users": [ln.strip() for ln in acl.splitlines()[:4]] if acl else None,
            "container_stderr_tail": err, "events": events}
    print(json.dumps(res, indent=1, ensure_ascii=False))
    ok = (res["container_reads_file"] and res["container_can_write_export_dir"] is False and res["stale_detected"]
          and res["new_instance_first_seen_unconfirmed"] and res["new_instance_fresh_after_confirmation"])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
