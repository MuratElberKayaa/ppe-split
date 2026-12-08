"""FAZ 07-A ölçüm araçları: süreç ağacı kimliği (PID yeniden kullanımı), rol ve başlatıcı ayrımı, yalnız kendi ağacına
erişim, GPU yok/hatalı -> 'ölçülemedi', WSL VM kapsamı, sınırlı JSONL (döndürme, disk dolu), bozuk satır toleransı,
kamera dosyası beyaz listesi (gizli bilgi yok), yeniden başlatmada seri ayrımı, toplayıcı belleğinin sınırı ve
benchmark ön kontrolünün FAIL-CLOSED davranışı. Docker/dedektör/GPU gerektirmez.
Proje kökünden:  detector\\.venv\\Scripts\\python -m pytest -q tools/reliability/test_perfmon.py"""
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import perfbench  # noqa: E402
import perfmon  # noqa: E402

MiB = 2 ** 20
SECRET = "rtsp://admin:S3cr3t@10.1.2.3/live"


# ---------------------------------------------------------------- sahte psutil
class NoSuchProcess(Exception):
    pass


class FakeProc:
    def __init__(self, ps, pid, ctime, cmd, ppid=None, rss=100, uss=60, children=()):
        self.ps, self.pid, self._ctime, self._cmd, self._ppid = ps, pid, ctime, cmd, ppid
        self.rss, self.uss, self._children, self.alive = rss, uss, list(children), True

    def _check(self):
        if not self.alive:
            raise NoSuchProcess(self.pid)

    def create_time(self):
        self._check()
        return self._ctime

    def cmdline(self):
        self._check()
        self.ps.cmdline_reads.append(self.pid)
        return list(self._cmd)

    def children(self, recursive=False):
        self._check()
        out = []
        for c in self._children:
            out.append(c)
            if recursive:
                out += c.children(recursive=True)
        return [c for c in out if c.alive]

    def ppid(self):
        return self._ppid

    def oneshot(self):
        class _C:
            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False
        return _C()

    def memory_info(self):
        self._check()
        return SimpleNamespace(rss=self.rss * MiB, private=self.rss * 3 * MiB)

    def memory_full_info(self):
        self._check()
        return SimpleNamespace(uss=self.uss * MiB)

    def cpu_percent(self, _):
        return 10.0

    def num_threads(self):
        return 4

    def num_handles(self):
        return 50

    def name(self):
        return "conhost.exe"


class FakePs:
    Error = NoSuchProcess

    def __init__(self):
        self.procs, self.cmdline_reads, self.process_calls = {}, [], []

    def add(self, p):
        self.procs[p.pid] = p
        return p

    def Process(self, pid):                                     # noqa: N802
        self.process_calls.append(pid)
        p = self.procs.get(pid)
        if p is None or not p.alive:
            raise NoSuchProcess(pid)
        return p


def tree(ps):
    w1 = ps.add(FakeProc(ps, 30, 3.0, ["py", "-c", "from multiprocessing.spawn import spawn_main; spawn_main()"],
                         ppid=21, rss=900, uss=700))
    w2 = ps.add(FakeProc(ps, 31, 3.1, ["py", "-c", "from multiprocessing.spawn import spawn_main; spawn_main()"],
                         ppid=21, rss=880, uss=690))
    det = ps.add(FakeProc(ps, 21, 2.0, ["C:/base/python.exe", "detector.py", SECRET], ppid=20, rss=40, uss=20,
                          children=[w1, w2]))
    launcher = ps.add(FakeProc(ps, 20, 1.9, ["C:/venv/Scripts/python.exe", "detector.py", SECRET], ppid=10, rss=4,
                               uss=1, children=[det]))
    sup = ps.add(FakeProc(ps, 10, 1.0, ["python", "supervisor.py", "run"], rss=27, uss=15, children=[launcher]))
    return sup, launcher, det, w1, w2


# ---------------------------------------------------------------- süreç ağacı
def test_roles_launcher_and_memory_bounds():
    ps = FakePs()
    tree(ps)
    s = perfmon.ProcTree(10, ps=ps).sample()
    roles = sorted(r["role"] for r in s["processes"])
    assert roles == ["camera_worker", "camera_worker", "detector_main", "detector_main_launcher", "supervisor"]
    t = s["totals"]
    assert t["rss_sum_mb_upper_bound"] == 900 + 880 + 40 + 4 + 27
    assert t["uss_sum_mb_lower_bound"] == 700 + 690 + 20 + 1 + 15
    assert t["uss_sum_mb_lower_bound"] < t["rss_sum_mb_upper_bound"]
    assert s["by_role"]["camera_worker"]["count"] == 2 and "detector_main_launcher" not in s["by_role"]
    assert t["count_excluding_launchers"] == 4


def test_command_lines_and_secrets_never_leave_the_collector():
    ps = FakePs()
    tree(ps)
    pt = perfmon.ProcTree(10, ps=ps)
    blob = json.dumps(pt.sample())
    assert "S3cr3t" not in blob and "rtsp" not in blob and "detector.py" not in blob
    assert all("S3cr3t" not in str(v) for v in pt._cache.values())          # bellekte de yalnız özet


def test_only_own_tree_is_touched():
    ps = FakePs()
    tree(ps)
    stranger = ps.add(FakeProc(ps, 999, 1.0, ["python", "career_agent.py", "--token", "X"]))
    perfmon.ProcTree(10, ps=ps).sample()
    assert ps.process_calls == [10]                             # yalnız kök; gerisi kökün çocukları
    assert stranger.pid not in ps.cmdline_reads


def test_pid_reuse_creates_new_identity_and_dead_processes_are_dropped():
    ps = FakePs()
    sup, launcher, det, w1, w2 = tree(ps)
    pt = perfmon.ProcTree(10, ps=ps)
    first = {r["pid"]: r["id"] for r in pt.sample()["processes"]}
    w1.alive = False                                            # işçi öldü, aynı PID yeni süreçle geri geldi
    det._children = [w2, ps.add(FakeProc(ps, 30, 9.0, w1._cmd, ppid=21, rss=950, uss=720))]
    second = {r["pid"]: r["id"] for r in pt.sample()["processes"]}
    assert first[30] != second[30] and first[31] == second[31]
    assert all(k[1] != 3.0 for k in pt._cache if k[0] == 30)   # eski kimlik önbellekten çıktı


def test_root_change_and_dead_root():
    ps = FakePs()
    sup, *_ = tree(ps)
    pt = perfmon.ProcTree(10, ps=ps)
    sup.alive = False
    s = pt.sample()
    assert s["root_alive"] is False and s["processes"] == []
    new = ps.add(FakeProc(ps, 11, 50.0, ["python", "supervisor.py", "run"]))
    pt.set_root(11)
    s = pt.sample()
    assert s["root_alive"] and [r["pid"] for r in s["processes"]] == [new.pid]


# ---------------------------------------------------------------- GPU / WSL
def _runner(stdout="", rc=0, exc=None):
    def run(*a, **kw):
        if exc is not None:
            raise exc
        return SimpleNamespace(returncode=rc, stdout=stdout)
    return run


def test_gpu_absent_or_failing_is_unavailable_not_zero():
    g = perfmon.gpu_snapshot(_runner(exc=FileNotFoundError()), use_nvml=False)
    assert g == {"status": "unavailable", "reason": "nvidia_smi_not_found", "gpus": []}
    assert perfmon.gpu_snapshot(_runner(rc=9), use_nvml=False)["status"] == "unavailable"
    assert perfmon.gpu_snapshot(_runner(exc=subprocess.TimeoutExpired("x", 1)), use_nvml=False)["status"] == "error"
    assert perfmon.gpu_snapshot(_runner("garbage"), use_nvml=False)["status"] == "error"


def test_gpu_unsupported_fields_are_none():
    g = perfmon.gpu_snapshot(_runner("RTX 3050, [N/A], 512, 4096, [N/A], [Not Supported]\n"), use_nvml=False)
    assert g["status"] == "ok"
    x = g["gpus"][0]
    assert x["util_pct"] is None and x["temp_c"] is None and x["power_w"] is None and x["mem_used_mb"] == 512.0
    assert x["scope"] == "device_wide"


def test_wsl_vm_reads_memory_only_of_vmmem():
    class P:
        def __init__(self, name, rss):
            self.info, self._rss = {"name": name}, rss

        def memory_info(self):
            if not self.info["name"].lower().startswith("vmmem"):
                raise AssertionError("başka sürecin belleği okundu")
            return SimpleNamespace(rss=self._rss)
    procs = [P("vmmemWSL", 2048 * MiB), P("chrome.exe", 1), P("python.exe", 1)]
    w = perfmon.wsl_vm_snapshot(lambda attrs: iter(procs))
    assert w == {"status": "ok", "processes": 1, "working_set_mb": 2048, "scope": "wsl2_vm_host_view"}
    assert perfmon.wsl_vm_snapshot(lambda attrs: iter([]))["status"] == "not_running"


# ---------------------------------------------------------------- JSONL
def test_jsonl_rotates_and_keeps_bounded_files(tmp_path):
    w = perfmon.BoundedJsonl(tmp_path / "s.jsonl", max_bytes=2000, keep=2, min_free_bytes=0)
    for i in range(200):
        assert w.write({"i": i, "pad": "x" * 50})
    w.close()
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["s.jsonl", "s.jsonl.1", "s.jsonl.2"]
    assert all(p.stat().st_size <= 2000 for p in tmp_path.iterdir())
    assert w.stats["rotations"] > 2 and w.stats["written"] == 200


def test_jsonl_suspends_when_disk_low_and_resumes(tmp_path):
    free = {"v": 10 * MiB}
    w = perfmon.BoundedJsonl(tmp_path / "s.jsonl", min_free_bytes=100 * MiB, free_probe=lambda p: free["v"])
    assert w.write({"a": 1}) is False and w.stats["status"] == "suspended_disk_low" and w.stats["dropped"] == 1
    free["v"] = 500 * MiB
    assert w.write({"a": 2}) is True and w.stats["status"] == "ok"
    w.close()
    rows, bad = perfmon.read_jsonl(tmp_path / "s.jsonl")
    assert rows == [{"a": 2}] and bad == 0


def test_corrupt_lines_do_not_affect_others(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text('{"a":1}\nNOT JSON\n[1,2]\n{"a":2}\n{"a":3, "trunc', encoding="utf-8")
    rows, bad = perfmon.read_jsonl(p)
    assert rows == [{"a": 1}, {"a": 2}] and bad == 3


# ---------------------------------------------------------------- kamera dosyaları
def _health(cid="cam1", inst="a1b2c3d4e5f6", processed=100, state="connected", fps=12.5, origin="synthetic"):
    return {"camera_id": cid, "pid": 4242, "state": state, "last_error": SECRET,
            "run": {"source": SECRET, "source_kind": "rtsp"}, "flags": ["lagging", SECRET],
            "resources": {"rss_mb": 50.0, "gpu_status": "not_cuda_device"},
            "perf": {"instance_id": inst, "origin": origin, "profile": "A-steady",
                     "fps": {"processed_window": fps, "expected_processed": 12.5, "vid_stride": 2},
                     "frames": {"processed": processed, "skipped_stride": processed, "dropped_load": None,
                                "dropped_load_basis": "not_observable_in_loader"},
                     "queue": {"mode": "stream_buffer", "capacity": 30, "depth": {"n": 3, "p50": 1.0}},
                     "latency_ms": {"inference_ms": {"n": 100, "p50": 20.0, "p95": 25.0, "p99": 28.0, "max": 30.0},
                                    "evil_ms": {"n": 1}},
                     "lag_sec": {"current": 0.1, "basis": "nominal_fps_assumed"}}}


def test_read_cameras_whitelists_and_counts_bad_files(tmp_path):
    (tmp_path / "cam1.health.json").write_text(json.dumps(_health()), encoding="utf-8")
    (tmp_path / "bad.health.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "x.health.json").write_text(json.dumps(_health(cid="../etc")), encoding="utf-8")
    (tmp_path / "cam1.status.json").write_text(json.dumps(
        {"camera_id": "cam1", "pending_count": 2, "url": SECRET,
         "latency": {"delivery_live_ms": {"n": 5, "p50": 1.5}, "clock_anomalies": 0}}), encoding="utf-8")
    cams, errors = perfmon.read_cameras(tmp_path)
    assert list(cams) == ["cam1"] and errors == 2
    c = cams["cam1"]
    assert c["fps"]["processed_window"] == 12.5 and c["queue"]["capacity"] == 30
    assert c["delivery"]["pending"] == 2 and c["delivery"]["latency_ms"]["delivery_live_ms"]["p50"] == 1.5
    assert set(c["latency_ms"]) == {"inference_ms"} and c["flags"] == ["lagging"]
    blob = json.dumps(cams)
    assert "S3cr3t" not in blob and "rtsp" not in blob


def _sample(seq, mono, cams):
    return {"type": "sample", "seq": seq, "mono": mono, "host": {"ram_available_mb": 1000, "cpu_pct": 10},
            "tree": {"totals": {}, "by_role": {}, "processes": []}, "gpu": {"status": "unavailable"},
            "wsl_vm": {}, "self": {"cpu_pct": 1.0, "rss_mb": 40, "sample_ms": 5}, "cameras": cams}


def test_summary_keeps_restarted_worker_series_separate():
    rows = []
    for i in range(10):                                         # ilk süreç: 100 -> 190
        rows.append(_sample(i, i * 2.0, {"cam1": perfmon.camera_from_health(_health(processed=100 + 10 * i), 1.0)}))
    for i in range(10, 20):                                     # yeniden başlatılan süreç: sayaç 0'dan
        rows.append(_sample(i, i * 2.0, {"cam1": perfmon.camera_from_health(
            _health(inst="ffffff000000", processed=(i - 10) * 10), 1.0)}))
    s = perfmon.summarize(rows)["cameras"]["cam1"]
    assert s["instances"] == 2 and s["restarts_observed"] == 1
    d = s["by_instance"]
    assert d["a1b2c3d4e5f6"]["frames_delta"]["processed"] == 90
    assert d["ffffff000000"]["frames_delta"]["processed"] == 90   # eksi fark yok, birleştirme yok


def test_summary_excludes_stale_and_disconnected_samples_from_fps():
    rows = [_sample(i, i * 2.0, {"cam1": perfmon.camera_from_health(_health(fps=12.5), 1.0)}) for i in range(6)]
    rows += [_sample(6, 12.0, {"cam1": perfmon.camera_from_health(_health(fps=0.0), 60.0)})]          # eski dosya
    rows += [_sample(7, 14.0, {"cam1": perfmon.camera_from_health(_health(fps=0.0, state="reconnecting"), 1.0)})]
    inst = perfmon.summarize(rows)["cameras"]["cam1"]["by_instance"]["a1b2c3d4e5f6"]
    assert inst["connected_samples"] == 6 and inst["fps_window"]["p50"] == 12.5


def _hist_health(processed, slow, fast, edges=None, schema=None):
    import perfstats
    h = perfstats.LatencyHistogram()
    for _ in range(fast):
        h.add(20.0)
    for _ in range(slow):
        h.add(150.0)
    d = h.to_dict()
    if schema:
        d["schema"] = schema
    doc = _health(processed=processed)
    doc["perf"]["latency_hist_ms"] = {"edges_ms": edges or list(perfstats.HIST_EDGES_MS), "inference_ms": d,
                                      "evil_ms": d}
    return doc


def test_event_counters_are_whitelisted_numbers_and_summary_keeps_instance_max():
    doc = _health()
    doc["counters"] = {"events_start": 7, "events_end": 3, "events_ongoing": SECRET, "evil": 99}
    c = perfmon.camera_from_health(doc, 1.0)
    assert c["events_produced"] == {"start": 7, "end": 3, "ongoing": None}
    assert SECRET not in json.dumps(c) and "evil" not in json.dumps(c["events_produced"])
    later = dict(c, events_produced={"start": 9, "end": None, "ongoing": 1})   # son örnekte 'end' okunamadı
    cams = perfmon._cameras([{"mono": 1.0, "cameras": {"cam1": c}}, {"mono": 2.0, "cameras": {"cam1": later}}])
    assert cams["cam1"]["by_instance"]["a1b2c3d4e5f6"]["events_produced_last"] == {"start": 9, "end": 3, "ongoing": 1}


def test_histogram_is_whitelisted_and_rejected_when_schema_or_edges_differ():
    c = perfmon.camera_from_health(_hist_health(100, 1, 9), 1.0)
    assert set(c["latency_hist_ms"]) == {"inference_ms"} and sum(c["latency_hist_ms"]["inference_ms"]["counts"]) == 10
    assert perfmon.camera_from_health(_hist_health(100, 1, 9, edges=[1, 2, 3]), 1.0)["latency_hist_ms"] is None
    assert perfmon.camera_from_health(_hist_health(100, 1, 9, schema="hist-v0"), 1.0)["latency_hist_ms"] is None
    bad = _hist_health(100, 1, 9)
    bad["perf"]["latency_hist_ms"]["inference_ms"]["counts"][0] = -1
    assert perfmon.camera_from_health(bad, 1.0)["latency_hist_ms"] is None


def test_run_latency_excludes_warmup_and_gives_exact_threshold_share():
    import perfstats
    # süreç başı: 50 yavaş kare (150 ms); sonra her örnekte +99 hızlı (20 ms), +1 yavaş -> sonrası tam %1 aşım
    rows = [_sample(0, 0.0, {"cam1": perfmon.camera_from_health(_hist_health(100, 50, 0), 1.0)})]
    for i in range(1, 11):
        rows.append(_sample(i, 10.0 * i, {"cam1": perfmon.camera_from_health(_hist_health(100 + i, 50 + i, 99 * i), 1.0)}))
    r = perfmon.summarize(rows, warmup_sec=5.0)["cameras"]["cam1"]["by_instance"]["a1b2c3d4e5f6"]["latency_ms_run"]
    inf = r["inference_ms"]
    # ilk kullanılan örnek (t=10) zaten 51 yavaş + 99 hızlı içerir: fark = 9 yavaş + 891 hızlı
    assert inf["n"] == 900 and inf["share_above"]["100"] == pytest.approx(0.01)
    assert inf["p99_le"] == 20 and inf["p50_bucket_ms"] == [15, 20] and inf["basis"] == "cumulative_histogram_delta"
    raw = rows[-1]["cameras"]["cam1"]["latency_hist_ms"]["inference_ms"]["counts"]
    assert perfstats.hist_share_above(raw, 100) > 0.05             # süreç başından birikimli: ısınma dahil -> yanlış


def test_summary_slope_not_computed_for_short_windows():
    rows = [_sample(i, i * 2.0, {}) for i in range(20)]
    s = perfmon.summarize(rows)
    assert s["tree"]["rss_sum_mb_upper_bound"]["slope_per_hour"] is None and s["slope_note"]


def test_collector_memory_is_bounded_and_records_run_identity(tmp_path):
    col = perfmon.Collector(tmp_path, root_pid=None, interval=0.02, ring=5, prov={"profile": "t"},
                            gpu_fn=lambda: {"status": "unavailable", "reason": "test", "gpus": []},
                            wsl_fn=lambda: {"status": "not_running"}, min_free_bytes=0)
    col.start()
    time.sleep(0.6)
    col.stop()
    assert len(col.ring) == 5 and col.seq > 5
    rows, bad = perfmon.read_jsonl(tmp_path / "samples.jsonl")
    assert bad == 0 and rows[0]["type"] == "run_start" and rows[-1]["type"] == "run_end"
    assert {r["run_id"] for r in rows} == {col.run_id}
    seqs = [r["seq"] for r in rows if r["type"] == "sample"]
    assert seqs == sorted(seqs) and rows[1]["gpu"]["status"] == "unavailable"


def test_provenance_has_ids_only(tmp_path):
    m = tmp_path / "best.pt"
    m.write_bytes(b"weights")
    p = perfmon.provenance(profile="A-steady", cameras=["cam1", SECRET], model_path=m)
    assert p["cameras"] == ["cam1"] and p["model"]["sha256"] == perfmon.file_sha256(m)
    assert "S3cr3t" not in json.dumps(p)


# ---------------------------------------------------------------- benchmark ön kontrolü
def _pf(profile, cams, avail_mb, free_mb=50_000):
    return perfbench.preflight(profile, cams, Path("."), mem_probe=lambda: avail_mb * MiB if avail_mb is not None
                               else None, disk_probe=lambda p: free_mb * MiB, python_count=3,
                               wsl={"working_set_mb": 2000}, gpu={"status": "unavailable", "gpus": []})


def test_preflight_fail_closed():
    assert _pf("model", 1, 1900)["decision"] == "BLOCKED"            # bu makinenin gerçek durumu (~1.9 GB)
    assert _pf("model", 1, None)["decision"] == "BLOCKED"            # ölçülemeyen bellek
    assert _pf("model", 1, 3000)["decision"] == "PASS"
    assert _pf("model", 4, 3000)["decision"] == "BLOCKED"            # kamera başına ~1.6 GB
    assert _pf("fake", 4, 900)["decision"] == "PASS"
    assert _pf("fake", 1, 9000, free_mb=100)["blocked_by"] == ["disk_free"]

    def boom():
        raise OSError("x")
    r = perfbench.preflight("decode", 1, Path("."), mem_probe=boom, disk_probe=lambda p: 10**12, python_count=0,
                            wsl={}, gpu={"status": "unavailable", "gpus": []})
    assert r["decision"] == "BLOCKED"


def test_ram_guard_trips_below_floor_or_when_unmeasurable():
    vals = iter([5000 * MiB, 300 * MiB])
    g = perfbench.RamGuard(400, probe=lambda: next(vals, 300 * MiB), every=0.01)
    g.start()
    assert g.tripped.wait(2)
    g.stop()
    g2 = perfbench.RamGuard(400, probe=lambda: None, every=0.01)
    g2.start()
    assert g2.tripped.wait(2)
    g2.stop()


def test_model_and_rtsp_profiles_never_execute_in_faz07a(monkeypatch, tmp_path):
    monkeypatch.setattr(perfbench, "preflight", lambda *a, **k: {"decision": "PASS", "checks": []})
    r = perfbench.run_model(SimpleNamespace(cams=1), tmp_path)
    assert r["verdict"] == "BLOCKED" and "not_executed" in r["reason"]
    assert perfbench.run_rtsp(SimpleNamespace(), tmp_path)["verdict"] == "BLOCKED"


def test_expected_fps_is_min_of_source_and_capacity():
    assert perfbench.expected_fps(25, 2, 20) == 12.5
    assert perfbench.expected_fps(25, 1, 60) == pytest.approx(16.667, abs=1e-3)
