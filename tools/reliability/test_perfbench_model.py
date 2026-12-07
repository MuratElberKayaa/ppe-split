"""FAZ 07-B: perfbench 'model' gerçek koşu yolu — model YÜKLENMEDEN sınanır (yalıtım, kapılar, korumalar, denetim).
Uçtan uca test gerçek supervisor + sahte dedektör (fake_detector.py) ile koşar; GPU ölçümü enjekte edilir."""
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import perfbench  # noqa: E402


def _args(**kw):
    base = dict(cams=1, seconds=10, warmup=0, imgsz=640, stride=2, stream_width=640, device="0", fps=25.0,
                interval=0.5, gpu_limit_mb=3600, execute=False)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _never_real_detector(monkeypatch):
    """Güvenlik: preflight sahte olduğu için gerçek model (detector.py) bu testlerde ASLA başlatılmamalı."""
    real = perfbench.subprocess.Popen

    def guarded(cmd, *a, **k):
        if "supervisor.py" in " ".join(map(str, cmd)) and "run" in cmd and "--entry" not in cmd:
            pytest.fail("test gerçek dedektörü başlatmaya çalıştı (--entry yok)")
        return real(cmd, *a, **k)
    monkeypatch.setattr(perfbench.subprocess, "Popen", guarded)


def _pass_preflight(*_a, **_k):
    return {"decision": "PASS", "checks": [], "abort_floor_mb": 1}


# ---------------------------------------------------------------- ortam yalıtımı
def test_model_env_scrubs_camera_credential_and_db_keys(tmp_path):
    base = {"PATH": "x", "VIDEO_SOURCES": "rtsp://real", "VIDEO_SOURCE": "rtsp://r2", "SOURCE_1": "rtsp://r3",
            "YOUTUBE_1": "y", "CAMERA_CRED_CAM9": "secret", "CAMERA_CONFIG_FILE": "cameras.json",
            "STORE_CREDENTIAL_CAMERAS": "cam9", "INGEST_TOKEN": "prod-token", "DASHBOARD_URL": "http://prod:8000",
            "DATABASE_URL": "postgres://prod", "PGPASSWORD": "pw", "LIVE_FRAME_POLICY": "fresh",
            "FAKE_PLAN": "[]", "IMGSZ": "960", "camera_cred_lower": "s"}
    env = perfbench.model_env(base, tmp_path, "http://127.0.0.1:9", _args(cams=2))
    for k in ("VIDEO_SOURCE", "SOURCE_1", "YOUTUBE_1", "CAMERA_CRED_CAM9", "CAMERA_CONFIG_FILE",
              "STORE_CREDENTIAL_CAMERAS", "DATABASE_URL", "PGPASSWORD", "FAKE_PLAN", "camera_cred_lower"):
        assert k not in env, k
    assert "rtsp" not in env["VIDEO_SOURCES"] and env["VIDEO_SOURCES"].count("[cam") == 2
    assert env["INGEST_TOKEN"] != "prod-token" and env["DASHBOARD_URL"] == "http://127.0.0.1:9"
    assert env["DETECTOR_ENV_FILE"] == "none" and env["LIVE_FRAME_POLICY"] == "fifo"
    assert env["IMGSZ"] == "640" and env["VID_STRIDE"] == "2" and env["STREAM_WIDTH"] == "640"   # açıkça
    assert env["OUTBOX_DIR"].startswith(str(tmp_path)) and env["PPE_CAMERA_LOCK_DIR"].startswith(str(tmp_path))
    assert env["PPE_PERF_ORIGIN"] == "benchmark" and "imgsz640" in env["PPE_BENCH_PROFILE"]


def test_model_sources_reuse_v1_v2_and_only_local_files():
    src = perfbench.model_sources(4)
    assert [s.split("]")[0] for s in src] == ["[cam1", "[cam2", "[cam3", "[cam4"]
    paths = [Path(s.split("=", 1)[1]) for s in src]
    assert [p.name for p in paths] == [perfbench.VIDEOS[v].name for v in ("V1", "V2", "V1", "V2")]
    assert all(p.parent == perfbench.DET / "videos" for p in paths)


# ---------------------------------------------------------------- kapılar
def test_blocked_preflight_never_starts_a_process(monkeypatch, tmp_path):
    monkeypatch.setattr(perfbench, "preflight", lambda *a, **k: {"decision": "BLOCKED", "checks": []})
    monkeypatch.setattr(perfbench.subprocess, "Popen", lambda *a, **k: pytest.fail("başlatılmamalıydı"))
    r = perfbench.run_model(_args(execute=True), tmp_path)
    assert r["verdict"] == "BLOCKED" and r["reason"] == "insufficient_resources"
    assert r["label"] == "OFFLINE CUDA BENCHMARK" and r["settings"]["imgsz"] == 640


def test_without_execute_flag_never_starts_even_if_resources_ok(monkeypatch, tmp_path):
    monkeypatch.setattr(perfbench, "preflight", _pass_preflight)
    monkeypatch.setattr(perfbench.subprocess, "Popen", lambda *a, **k: pytest.fail("başlatılmamalıydı"))
    r = perfbench.run_model(_args(execute=False), tmp_path)
    assert r["verdict"] == "BLOCKED" and r["reason"].startswith("not_executed")


def test_real_run_blocked_when_interpreter_lacks_torch(monkeypatch, tmp_path):
    monkeypatch.setattr(perfbench, "preflight", _pass_preflight)
    monkeypatch.setattr(perfbench, "interpreter_missing_modules", lambda *a, **k: ["torch"])
    monkeypatch.setattr(perfbench.subprocess, "Popen", lambda *a, **k: pytest.fail("başlatılmamalıydı"))
    r = perfbench.run_model(_args(execute=True), tmp_path)
    assert r["verdict"] == "BLOCKED" and r["reason"].startswith("interpreter_missing_modules")
    assert r["interpreter"]["missing_modules"] == ["torch"]


def test_model_checks_use_each_cameras_own_expected_fps():
    """V2 23.98 fps -> beklenen 11.99; sabit 12.5 kullanılsaydı 11.9 yanlışlıkla FAIL olurdu (S2, 2026-12-08)."""
    inst = lambda fps, exp: {"i": {"connected_samples": 300, "fps_window": {"p50": fps}, "expected_fps": exp,
                                   "lag_sec": {"p95": -0.05},
                                   "latency_ms_last_window": {"inference_ms": {"p95": 34.0}, "frame_ms": {"p95": 55.0}}}}
    res = {"cameras": ["cam1", "cam2", "cam3"],
           "summary": {"cameras": {"cam1": {"by_instance": inst(12.46, 12.5)}, "cam2": {"by_instance": inst(11.89, 11.99)},
                                   "cam3": {"by_instance": inst(11.89, None)}}},
           "delivery": {"outbox_states": {}, "missing": 0, "bad_bodies": 0},
           "gpu": {"max_device_mem_mb": 1100, "tripped": False}, "leftover_processes": 0}
    fps = {c["check"]: c for c in perfbench.model_checks(res, _args(cams=3)) if c["check"].endswith("_fps_p50")}
    assert fps["cam1_fps_p50"]["ok"] and fps["cam1_fps_p50"]["expected"] == 12.5
    assert fps["cam2_fps_p50"]["ok"] and fps["cam2_fps_p50"]["expected"] == 11.99
    assert fps["cam2_fps_p50"]["expected_basis"] == "telemetry"
    assert not fps["cam3_fps_p50"]["ok"] and fps["cam3_fps_p50"]["expected_basis"] == "cli_fps"   # telemetri yok -> 12.5


def test_interpreter_missing_modules_reports_absent_and_present():
    assert perfbench.interpreter_missing_modules(sys.executable, ("json", "no_such_mod_ppe_xyz")) == ["no_such_mod_ppe_xyz"]
    assert perfbench.interpreter_missing_modules(r"C:\no\such\python.exe", ("json",)) == ["json"]


def test_cli_defaults_are_explicit_640_stride2_plan_only(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(perfbench, "OUT", tmp_path)
    monkeypatch.setattr(perfbench, "run_model", lambda a, out: seen.update(vars(a)) or {"verdict": "BLOCKED"})
    assert perfbench.main(["model"]) == 3
    assert seen["imgsz"] == 640 and seen["stride"] == 2 and seen["stream_width"] == 640 and seen["execute"] is False
    with pytest.raises(SystemExit):
        perfbench.main(["model", "--cams", "3"])                       # yalnız 1/2/4 profilleri


# ---------------------------------------------------------------- korumalar / denetim
def test_gpu_guard_trips_above_limit_and_counts_unmeasured():
    vals = iter([500, None, 3700])
    g = perfbench.GpuGuard(3600, probe=lambda: next(vals, 3700), every=0.01)
    g.start()
    assert g.tripped.wait(2)
    g.stop()
    assert g.max_seen >= 3700 and g.unmeasured >= 1


def test_gpu_guard_unmeasurable_does_not_trip():
    g = perfbench.GpuGuard(3600, probe=lambda: None, every=0.01)
    g.start()
    assert not g.tripped.wait(0.2)
    g.stop()
    assert g.max_seen is None and g.unmeasured > 0


def test_outbox_audit_reads_states_read_only(tmp_path):
    d = tmp_path / "ob"
    d.mkdir()
    db = sqlite3.connect(d / "cam1.sqlite")
    db.execute("CREATE TABLE outbox (state TEXT, kind TEXT, msg_id TEXT)")
    db.executemany("INSERT INTO outbox VALUES (?,?,?)",
                   [("delivered", "event", "e1"), ("pending", "event", "e2"), ("dead", "report", "r1")])
    db.commit()
    db.close()
    (d / "notes.txt").write_text("x")                                  # sqlite olmayan dosya atlanır
    r = perfbench.outbox_audit(d)
    assert r["files"] == 1 and r["states"] == {"delivered": 1, "pending": 1, "dead": 1}
    assert r["event_ids"] == {"e1", "e2"}
    assert perfbench.outbox_audit(tmp_path / "yok")["files"] == 0


# ---------------------------------------------------------------- uçtan uca (sahte dedektör, model yok)
def test_execute_path_end_to_end_with_fake_detector(monkeypatch, tmp_path):
    monkeypatch.setattr(perfbench, "preflight", _pass_preflight)
    monkeypatch.setenv("CAMERA_CRED_CAM9", "sizmamali")
    monkeypatch.setenv("VIDEO_SOURCES", "rtsp://sizmamali")
    state = tmp_path / "state"
    state.mkdir()
    plan = perfbench.fake_plan(["cam1"], 16, fps=25.0, stride=2, infer_ms=10.0, jitter_ms=1.0, events_every=10,
                               scenario="steady")
    # p95 için >= 20 örnek (0.5 sn aralık)
    a = _args(execute=True, seconds=16, entry=perfbench.DET / "tests" / "fake_detector.py", supervisor_min_mb=0,
              gpu_probe=lambda: 123, after_scale=0.0,
              extra_env={"FAKE_PLAN": json.dumps([plan]), "FAKE_STATE_DIR": str(state), "FAKE_MAX_LIFETIME": "120",
                         "CAMERA_RECOVERY_MIN_AVAILABLE_MB": "0"})
    out = tmp_path / "out"
    out.mkdir()
    r = perfbench.run_model(a, out)
    assert r["stop_reason"] == "duration", r
    assert r["leftover_processes"] == 0 and r["process_tree_seen"] >= 2
    assert r["gpu"]["max_device_mem_mb"] == 123 and not r["gpu"]["tripped"]
    d = r["delivery"]
    assert d["missing"] == 0 and d["bad_bodies"] == 0 and d["received_unique"] > 0, (d, r["summary"].get("cameras"))
    assert all(d["outbox_states"].get(k, 0) == 0 for k in ("pending", "dead", "quarantined"))
    assert (out / "samples.jsonl").is_file() and r["summary"].get("samples", 0) > 0
    envs = [json.loads(f.read_text(encoding="utf-8")) for f in state.glob("env_*.json")]
    assert envs, "sahte dedektör ortam kaydı yok"
    for e in envs:                                                     # alt sürece geçen ANAHTARLAR
        assert "CAMERA_CRED_CAM9" not in e["keys"] and "IMGSZ" in e["keys"]
    assert not any(out.glob("perfB2-*")), "geçici klasör silinmeliydi"
    assert {c["check"] for c in r["checks"]} >= {"cam1_fps_p50", "outbox_events_received", "no_leftover_processes"}
    by = {c["check"]: c for c in r["checks"]}
    for k in ("cam1_fps_p50", "cam1_lag_p95_sec", "cam1_inference_ms_p95", "cam1_frame_ms_p95"):
        assert by[k]["value"] is not None, k                           # ölçüm gerçekten okunuyor (alan yolu doğru)


# ---------------------------------------------------------------- 07-B.2 işçi yeniden başlatma
def test_restart_eval_uses_device_memory_after_process_exit():
    rs = {"killed_pid": 10, "killed_exited": True, "killed_at_sec": 100.0, "restart_sec": 8.0,
          "main_before": [5], "main_after": [5], "gpu_before_kill_mb": 1000,
          "gpu_timeline": [(99, 1000), (103, 760), (110, 990), (150, 1010), (160, 1005)]}
    by = {c["check"]: c for c in perfbench.restart_eval(rs, base_gpu=750)}
    assert all(c["ok"] for c in by.values()), by
    leak = dict(rs, gpu_timeline=[(99, 1000), (103, 990), (150, 1300)])            # bellek dönmedi + büyüdü
    by = {c["check"]: c for c in perfbench.restart_eval(leak, base_gpu=750)}
    assert not by["gpu_released_after_kill"]["ok"] and not by["gpu_no_growth_after_restart"]["ok"]
    whole = dict(rs, main_after=[6], restart_sec=None)                                 # tüm dedektör yeniden başladı
    by = {c["check"]: c for c in perfbench.restart_eval(whole, base_gpu=750)}
    assert not by["detector_main_not_restarted"]["ok"] and not by["worker_restarted_within_30s"]["ok"]
    unmeasured = dict(rs, gpu_timeline=[(99, None), (103, None)])                      # ölçülemeyen = geçmez
    by = {c["check"]: c for c in perfbench.restart_eval(unmeasured, base_gpu=None)}
    assert not by["gpu_released_after_kill"]["ok"]


def test_worker_restart_end_to_end_kills_only_own_worker(monkeypatch, tmp_path):
    monkeypatch.setattr(perfbench, "preflight", _pass_preflight)
    state = tmp_path / "state"
    state.mkdir()
    plan = perfbench.fake_plan(["cam1"], 22, fps=25.0, stride=2, infer_ms=10.0, jitter_ms=1.0, events_every=10,
                               scenario="steady")
    a = _args(execute=True, seconds=22, scenario="worker_restart", kill_at=6,
              entry=perfbench.DET / "tests" / "fake_detector.py", supervisor_min_mb=0, gpu_probe=lambda: 123,
              after_scale=0.0,
              extra_env={"FAKE_PLAN": json.dumps([plan]), "FAKE_STATE_DIR": str(state), "FAKE_MAX_LIFETIME": "120",
                         "CAMERA_RECOVERY_MIN_AVAILABLE_MB": "0", "CAMERA_RECOVERY_BACKOFF_BASE_SEC": "0.5",
                         "CAMERA_RECOVERY_BACKOFF_MAX_SEC": "1", "CAMERA_RECOVERY_BACKOFF_JITTER": "0"})
    out = tmp_path / "out"
    out.mkdir()
    r = perfbench.run_model(a, out)
    by = {c["check"]: c for c in r["checks"]}
    for k in ("worker_killed_owned", "killed_process_exited", "worker_restarted_within_30s",
              "detector_main_not_restarted"):
        assert by[k]["ok"], (k, r["restart"])
    assert r["restart"]["new_pid"] != r["restart"]["killed_pid"]
    assert r["leftover_processes"] == 0 and r["stop_reason"] == "duration"
    assert (r["summary"]["cameras"]["cam1"]["instances"] or 0) >= 2                     # ayrı süreç örneği serisi


# ---------------------------------------------------------------- 07-B.2 / S5 ana süreç ve supervisor çökmesi
def test_crash_eval_requires_old_tree_gone_and_gpu_back():
    rs = {"scenario": "supervisor_restart", "target_role": "supervisor", "killed_pid": 1, "old_pids": [1, 2, 3],
          "old_alive_after_10s": 0, "killed_at_sec": 100, "restart_sec": 25, "gpu_before_kill_mb": 1000,
          "sup_before": 1, "sup_after": 9, "gpu_timeline": [(101, 760), (170, 1000)]}
    assert all(c["ok"] for c in perfbench.crash_eval(rs, 750))
    orphan = dict(rs, old_alive_after_10s=1, gpu_timeline=[(101, 990), (170, 1000)])     # Job Object çalışmadı
    by = {c["check"]: c for c in perfbench.crash_eval(orphan, 750)}
    assert not by["old_tree_gone_within_10s"]["ok"] and not by["gpu_released_after_kill"]["ok"]
    det = dict(rs, scenario="detector_crash", target_role="detector_main", sup_after=1, main_before=[4],
               main_after=[4])                                                            # ana süreç değişmedi
    by = {c["check"]: c for c in perfbench.crash_eval(det, 750)}
    assert by["supervisor_unchanged"]["ok"] and not by["detector_main_replaced"]["ok"]


@pytest.mark.parametrize("scenario", ["detector_crash", "supervisor_restart"])
def test_s5_end_to_end_with_fake_detector(monkeypatch, tmp_path, scenario):
    monkeypatch.setattr(perfbench, "preflight", _pass_preflight)
    state = tmp_path / "state"
    state.mkdir()
    plan = perfbench.fake_plan(["cam1"], 30, fps=25.0, stride=2, infer_ms=10.0, jitter_ms=1.0, events_every=10,
                               scenario="steady")
    a = _args(execute=True, seconds=30, scenario=scenario, kill_at=6,
              entry=perfbench.DET / "tests" / "fake_detector.py", supervisor_min_mb=0, gpu_probe=lambda: 123,
              after_scale=0.0,
              extra_env={"FAKE_PLAN": json.dumps([plan]), "FAKE_STATE_DIR": str(state), "FAKE_MAX_LIFETIME": "120",
                         "CAMERA_RECOVERY_MIN_AVAILABLE_MB": "0"})
    out = tmp_path / "out"
    out.mkdir()
    r = perfbench.run_model(a, out)
    by = {c["check"]: c for c in r["checks"]}
    keys = ["target_killed_owned", "old_tree_gone_within_10s", "recovered_within_60s"]
    keys += ["supervisor_unchanged", "detector_main_replaced"] if scenario == "detector_crash" \
        else ["new_supervisor_started"]
    for k in keys:
        assert by[k]["ok"], (k, by[k], r["restart"])
    assert r["leftover_processes"] == 0 and r["stop_reason"] == "duration"
