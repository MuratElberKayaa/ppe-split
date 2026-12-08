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


def test_model_sources_video_choice_for_events_and_rejects_unknown(tmp_path):
    src = perfbench.model_sources(1, ("V2",))                          # V1 olay üretmez: replay için V2
    assert Path(src[0].split("=", 1)[1]).name == perfbench.VIDEOS["V2"].name
    env = perfbench.model_env({}, tmp_path, "http://127.0.0.1:9", _args(videos="V2"))
    assert perfbench.VIDEOS["V2"].name in env["VIDEO_SOURCES"] and perfbench.VIDEOS["V1"].name not in env["VIDEO_SOURCES"]
    for bad in (("V3",), (), ("rtsp://x",)):
        with pytest.raises(ValueError):
            perfbench.model_sources(1, bad)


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


def test_model_checks_prefer_run_histogram_and_add_s9_p99():
    import perfstats
    n = len(perfstats.HIST_EDGES_MS) + 1
    e = perfstats.HIST_EDGES_MS

    def counts(**at):                                              # {"kova_üst_sınırı": adet}
        c = [0] * n
        for k, v in at.items():
            c[e.index(float(k.replace("_", ".")) if "_" in k else int(k))] += v
        return c
    run = {"inference_ms": {"n": 1000, "counts": counts(**{"20": 985, "150": 15}), "p95_le": 20, "p99_le": 150},
           "frame_ms": {"n": 1000, "counts": counts(**{"50": 990, "200": 10}), "p95_le": 50, "p99_le": 50},
           "event_to_outbox_ms": {"n": 10, "counts": counts(**{"20": 10}), "p95_le": None, "p99_le": None}}
    last = {"inference_ms": {"p95": 99.0}, "frame_ms": {"p95": 99.0}}   # son pencere kötü: kullanılmamalı
    res = {"cameras": ["cam1"], "summary": {"cameras": {"cam1": {"by_instance": {"i": {
        "connected_samples": 10, "fps_window": {"p50": 12.5}, "expected_fps": 12.5, "lag_sec": {"p95": 0.0},
        "latency_ms_last_window": last, "latency_ms_run": run}}}}},
        "delivery": {"outbox_states": {}, "missing": 0, "bad_bodies": 0}, "gpu": {"max_device_mem_mb": 1, "tripped": False},
        "leftover_processes": 0}
    by = {c["check"]: c for c in perfbench.model_checks(res, _args())}
    assert by["cam1_inference_ms_p95"]["basis"] == "run_histogram" and by["cam1_inference_ms_p95"]["ok"]
    assert by["cam1_frame_ms_p95"]["ok"] and by["cam1_frame_ms_p95"]["share_above"] == pytest.approx(0.01)
    assert not by["cam1_inference_ms_p99_run"]["ok"] and by["cam1_inference_ms_p99_run"]["share_above"] == 0.015
    assert by["cam1_frame_ms_p99_run"]["ok"]                        # %1.0 aşım: p99 <= 250 hâlâ geçerli
    assert "cam1_event_to_outbox_ms_p95_run" not in by              # 10 örnek < 20: kontrol uydurulmaz
    del res["summary"]["cameras"]["cam1"]["by_instance"]["i"]["latency_ms_run"]       # eski telemetri
    by = {c["check"]: c for c in perfbench.model_checks(res, _args())}
    assert by["cam1_inference_ms_p95"]["basis"] == "last_window" and not by["cam1_inference_ms_p95"]["ok"]
    assert "cam1_inference_ms_p99_run" not in by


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
    db.execute("CREATE TABLE outbox (state TEXT, kind TEXT, msg_id TEXT, event_type TEXT, body TEXT)")
    db.executemany("INSERT INTO outbox VALUES (?,?,?,?,?)",
                   [("delivered", "event", "e1", "start", '{"camera_id":"cam1"}'),
                    ("pending", "event", "e2", "end", "bozuk"), ("dead", "report", "r1", None, "{}")])
    db.commit()
    db.close()
    (d / "notes.txt").write_text("x")                                  # sqlite olmayan dosya atlanır
    r = perfbench.outbox_audit(d)
    assert r["files"] == 1 and r["states"] == {"delivered": 1, "pending": 1, "dead": 1}
    assert r["event_ids"] == {"e1", "e2"}
    assert r["by_cam_type"] == {("cam1", "start"): {"e1"}, (None, "end"): {"e2"}}   # bozuk gövde: kamerasız
    assert perfbench.outbox_audit(tmp_path / "yok")["files"] == 0


def test_pending_events_snapshot_reads_wal_copy_without_touching_live_outbox(tmp_path):
    d = tmp_path / "ob"
    d.mkdir()
    w = sqlite3.connect(d / "cam1.sqlite3")
    w.execute("PRAGMA journal_mode=WAL")
    w.execute("PRAGMA locking_mode=EXCLUSIVE")                         # dedektör gibi: canlı dosya başkasına kapalı
    w.execute("CREATE TABLE outbox (state TEXT, kind TEXT, msg_id TEXT)")
    w.executemany("INSERT INTO outbox VALUES (?,?,?)", [("pending", "event", "e1"), ("delivered", "event", "e2"),
                                                       ("pending", "report", "r1"), ("pending", "event", "e3")])
    w.commit()
    w.close()                                                          # süreç öldü: WAL denetim noktasız kalabilir
    before = sorted(p.name for p in d.iterdir())
    assert perfbench.pending_events_snapshot(d) == {"e1", "e3"}
    assert sorted(p.name for p in d.iterdir()) == before              # canlı klasöre dosya eklenmedi/silinmedi
    assert perfbench.pending_events_snapshot(tmp_path / "yok") is None
    (tmp_path / "bos").mkdir()
    assert perfbench.pending_events_snapshot(tmp_path / "bos") is None  # okunacak outbox yok: kanıt yok


def test_sink_outage_returns_503_and_counts_nothing():
    import urllib.error
    import urllib.request
    sink = perfbench.Sink().start()
    try:
        def post(path, body):
            req = urllib.request.Request(sink.url + path, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                return urllib.request.urlopen(req, timeout=5).status
            except urllib.error.HTTPError as e:
                return e.code
        sink.outage.set()
        assert post("/ingest/events", {"events": [{"event_id": "a"}]}) == 503
        assert post("/ingest/report", {}) == 503
        assert sink.events == set() and sink.reports == 0 and sink.rejected == 2 and sink.rejected_events == {"a"}
        sink.outage.clear()
        assert post("/ingest/events", {"events": [{"event_id": "a"}]}) == 200 and sink.events == {"a"}
    finally:
        sink.stop()


def test_replay_eval_requires_pending_events_all_delivered_and_counter():
    ok = {"pending_events_at_kill": 5, "not_delivered": 0, "old_alive_at_outage_end": 0, "replayed_total": 7}
    assert all(c["ok"] for c in perfbench.replay_eval(ok))
    for bad, key in (({"pending_events_at_kill": 0, "not_delivered": 0}, "replay_events_delivered"),   # sınanmadı
                     ({"not_delivered": 1}, "replay_events_delivered"),
                     ({"old_alive_at_outage_end": 1}, "replay_old_process_gone_before_outage_end"),
                     ({"replayed_total": 0}, "replay_counted_by_new_instance")):
        by = {c["check"]: c for c in perfbench.replay_eval(dict(ok, **bad))}
        assert not by[key]["ok"], (bad, by[key])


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
    # telemetri -> sağlık dosyası -> perfmon örneği -> özet: tüm koşu histogramı uçtan uca taşınıyor
    assert by["cam1_inference_ms_p95"]["basis"] == "run_histogram" and by["cam1_frame_ms_p95"]["basis"] == "run_histogram"
    run = max(r["summary"]["cameras"]["cam1"]["by_instance"].values(),
              key=lambda v: v.get("connected_samples") or 0)["latency_ms_run"]          # kontrollerin kullandığı örnek
    assert run["inference_ms"]["n"] > 0 and run["inference_ms"]["share_above"]["100"] == 0.0   # sahte çıkarım ~10 ms
    ev = by["cam1_events_produced_vs_delivered"]                       # üretim sayacı -> teslim çapraz kontrolü
    assert ev["ok"] and ev["by_type"]["start"]["produced"] > 0, ev
    assert ev["by_type"]["start"]["missing_lower_bound"] == 0


# ---------------------------------------------------------------- olay sayacı çapraz kontrolü
def _ev_summ(**insts):
    return {"cameras": {"cam1": {"by_instance": {k: {"events_produced_last": v} for k, v in insts.items()}}}}


def test_event_count_eval_sums_instances_and_unions_sink_with_outbox():
    ids = {f"e{i}" for i in range(6)}
    summ = _ev_summ(a={"start": 4, "end": 0, "ongoing": 9}, b={"start": 2, "end": 0, "ongoing": 0})
    # 5 olay sink'te, 1 olay yalnız outbox'ta (bekliyor), 1 olay ikisinde de: toplam 6 = üretilen
    by = perfbench.event_count_eval(summ, {("cam1", "start"): set(sorted(ids)[:5])},
                                    {("cam1", "start"): {"e4", "e5"}})[0]
    assert by["ok"] and by["instances"] == 2
    s = by["by_type"]["start"]
    assert (s["produced"], s["received_unique"], s["outbox_only"], s["missing_lower_bound"]) == (6, 5, 1, 0)
    assert by["by_type"]["ongoing"]["missing_lower_bound"] == 9     # ongoing bilinçli atılabilir: rapor, kontrol değil


def test_event_count_eval_flags_events_never_written_to_outbox():
    summ = _ev_summ(a={"start": 5, "end": 3, "ongoing": 0})
    rec = {("cam1", "start"): {"a", "b", "c", "d", "e"}, ("cam1", "end"): {"x", "y"}}   # 1 end hiç outbox'a girmedi
    by = perfbench.event_count_eval(summ, rec, {})[0]
    assert not by["ok"] and by["by_type"]["end"]["missing_lower_bound"] == 1
    assert by["by_type"]["start"]["missing_lower_bound"] == 0


def test_event_count_eval_unmeasurable_counter_cannot_pass():
    by = perfbench.event_count_eval(_ev_summ(a={"start": None, "end": 0, "ongoing": 0}), {}, {})[0]
    assert not by["ok"] and by["by_type"]["start"]["produced"] is None
    # telemetri öncesi örnek grubu (sayaçsız, hiç bağlı değil) yok sayılır; bağlı ama sayaçsız süreç ölçülemez
    none = {"start": None, "end": None, "ongoing": None}
    summ = _ev_summ(unknown=none, a={"start": 1, "end": 0, "ongoing": 0})
    by = perfbench.event_count_eval(summ, {("cam1", "start"): {"e"}}, {})[0]
    assert by["ok"] and by["ignored_instances_without_counters"] == 1 and by["instances"] == 1
    summ["cameras"]["cam1"]["by_instance"]["unknown"]["connected_samples"] = 5
    assert not perfbench.event_count_eval(summ, {("cam1", "start"): {"e"}}, {})[0]["ok"]
    assert perfbench.event_count_eval({"cameras": {}}, {}, {}) == []


def test_event_loss_before_outbox_is_caught_end_to_end(monkeypatch, tmp_path):
    """Outbox denetimi (delivery.missing) yalnız outbox'a YAZILMIŞ olayları görür; burada sahte dedektör her 3. olayı
    sayıp hiç yazmıyor: outbox denetimi temiz kalır, üretim sayacı kontrolü kaybı yakalar."""
    monkeypatch.setattr(perfbench, "preflight", _pass_preflight)
    state = tmp_path / "state"
    state.mkdir()
    plan = perfbench.fake_plan(["cam1"], 16, fps=25.0, stride=2, infer_ms=10.0, jitter_ms=1.0, events_every=5,
                               scenario="steady", lose_every=3)
    a = _args(execute=True, seconds=16, entry=perfbench.DET / "tests" / "fake_detector.py", supervisor_min_mb=0,
              gpu_probe=lambda: 123, after_scale=0.0,
              extra_env={"FAKE_PLAN": json.dumps([plan]), "FAKE_STATE_DIR": str(state), "FAKE_MAX_LIFETIME": "120",
                         "CAMERA_RECOVERY_MIN_AVAILABLE_MB": "0"})
    out = tmp_path / "out"
    out.mkdir()
    r = perfbench.run_model(a, out)
    by = {c["check"]: c for c in r["checks"]}
    assert r["delivery"]["missing"] == 0                               # outbox denetimi kaybı GÖREMEZ
    ev = by["cam1_events_produced_vs_delivered"]
    s = ev["by_type"]["start"]
    assert not ev["ok"] and s["missing_lower_bound"] >= 1, ev
    # kaybolan = üretilenin ~1/3'ü; alt sınır bunu aşamaz (sayaç örneklemesi yalnız eksik sayabilir)
    assert s["missing_lower_bound"] <= s["produced"] // 3 + 1, ev
    assert r["verdict"] == "FAIL"


# ---------------------------------------------------------------- S7 uzun süreli
def _lr_rows(hours=4.0, step=60.0, uss=lambda t: 900.0, handles=lambda t: 2000, vram=lambda t: 1100.0,
             lag=lambda t: -0.08, rss=lambda t: 40.0, instance=lambda t: "i1"):
    rows, t = [{"type": "run_start"}], 0.0
    while t <= hours * 3600:
        rows.append({"type": "sample", "mono": 1000.0 + t,
                     "tree": {"processes": [{"role": "camera_worker", "id": f"w-{instance(t)}", "uss_mb": uss(t)},
                                            {"role": "supervisor", "id": "s", "uss_mb": 15.0}],
                              "totals": {"handles": handles(t)}},
                     "gpu": {"gpus": [{"mem_used_mb": vram(t)}]},
                     "cameras": {"cam1": {"state": "connected", "instance_id": instance(t), "lag_sec": {"current": lag(t)}}},
                     "self": {"rss_mb": rss(t)}})
        t += step
    return rows


def test_longrun_eval_passes_flat_series_and_ignores_first_hour():
    warm = lambda t: 600.0 + min(t, 3000) / 3000 * 300               # noqa: E731  ilk saatte 300 MB büyüme (oturma)
    by = {c["check"]: c for c in perfbench.longrun_eval(_lr_rows(uss=warm))}
    assert all(c["ok"] for c in by.values()), by
    assert by["worker_uss_slope_mb_per_h"]["value"] == pytest.approx(0.0, abs=1e-6)
    assert by["longrun_window_after_settle_sec"]["value"] == pytest.approx(3 * 3600)


def test_longrun_eval_flags_leak_handles_vram_lag_and_restarts():
    by = {c["check"]: c for c in perfbench.longrun_eval(_lr_rows(
        uss=lambda t: 900 + t / 3600 * 30, handles=lambda t: 2000 + int(t / 3600 * 50),
        vram=lambda t: 1100 + t / 3600 * 25, lag=lambda t: -0.08 + t / 3600 * 0.2,
        rss=lambda t: 40 + t / 3600 * 10, instance=lambda t: "i1" if t < 7200 else "i2"))}
    for k in ("handles_slope_per_h", "vram_slope_mb_per_h", "lag_slope_sec_per_h", "collector_rss",
              "no_worker_restarts", "worker_uss_slope_mb_per_h"):
        assert not by[k]["ok"], k
    assert by["no_worker_restarts"]["instances"] == {"cam1": 2}
    assert by["worker_uss_slope_mb_per_h"]["value"] == pytest.approx(30.0, rel=1e-3)   # yeniden başlayan işçi ayrı seri


def test_longrun_eval_short_run_cannot_pass():
    by = {c["check"]: c for c in perfbench.longrun_eval(_lr_rows(hours=1.05))}
    assert not by["longrun_window_after_settle_sec"]["ok"]
    assert by["worker_uss_slope_mb_per_h"]["value"] is None and not by["worker_uss_slope_mb_per_h"]["ok"]


def test_read_samples_includes_rotated_files_oldest_first(tmp_path):
    for name, seq in (("samples.jsonl.2", 1), ("samples.jsonl.1", 2), ("samples.jsonl", 3)):
        (tmp_path / name).write_text(json.dumps({"type": "sample", "seq": seq}) + "\nbozuk\n", encoding="utf-8")
    rows, bad = perfbench.read_samples(tmp_path)
    assert [r["seq"] for r in rows] == [1, 2, 3] and bad == 3


def test_longrun_end_to_end_stop_file_stops_cleanly(monkeypatch, tmp_path):
    import threading
    monkeypatch.setattr(perfbench, "preflight", _pass_preflight)
    state = tmp_path / "state"
    state.mkdir()
    plan = perfbench.fake_plan(["cam1"], 60, fps=25.0, stride=2, infer_ms=10.0, jitter_ms=1.0, events_every=10,
                               scenario="steady")
    a = _args(execute=True, seconds=60, scenario="longrun", settle=0.0, entry=perfbench.DET / "tests" / "fake_detector.py",
              supervisor_min_mb=0, gpu_probe=lambda: 123, after_scale=0.0,
              extra_env={"FAKE_PLAN": json.dumps([plan]), "FAKE_STATE_DIR": str(state), "FAKE_MAX_LIFETIME": "120",
                         "CAMERA_RECOVERY_MIN_AVAILABLE_MB": "0"})
    out = tmp_path / "out"
    out.mkdir()
    threading.Timer(8.0, lambda: (out / "STOP").write_text("", encoding="utf-8")).start()
    r = perfbench.run_model(a, out)
    assert r["stop_reason"] == "user_stop" and r["verdict"] == "STOPPED", r.get("stop_reason")
    assert r["leftover_processes"] == 0
    names = {c["check"] for c in r["checks"]}
    assert {"worker_uss_slope_mb_per_h", "vram_slope_mb_per_h", "no_worker_restarts"} <= names
    by = {c["check"]: c for c in r["checks"]}
    assert not by["longrun_window_after_settle_sec"]["ok"]            # < 10 dk: eğim kararı verilemez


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


@pytest.mark.parametrize("scenario", ["worker_restart", "detector_crash", "supervisor_restart"])
def test_replay_end_to_end_outage_before_kill_new_process_delivers(monkeypatch, tmp_path, scenario):
    monkeypatch.setattr(perfbench, "preflight", _pass_preflight)
    state = tmp_path / "state"
    state.mkdir()
    plan = perfbench.fake_plan(["cam1"], 36, fps=25.0, stride=2, infer_ms=10.0, jitter_ms=1.0, events_every=5,
                               scenario="steady")
    a = _args(execute=True, seconds=36, scenario=scenario, kill_at=10, outage_before=5,
              entry=perfbench.DET / "tests" / "fake_detector.py", supervisor_min_mb=0, gpu_probe=lambda: 123,
              after_scale=0.0,
              extra_env={"FAKE_PLAN": json.dumps([plan]), "FAKE_STATE_DIR": str(state), "FAKE_MAX_LIFETIME": "120",
                         "CAMERA_RECOVERY_MIN_AVAILABLE_MB": "0", "CAMERA_RECOVERY_BACKOFF_BASE_SEC": "0.5",
                         "CAMERA_RECOVERY_BACKOFF_MAX_SEC": "1", "CAMERA_RECOVERY_BACKOFF_JITTER": "0"})
    out = tmp_path / "out"
    out.mkdir()
    r = perfbench.run_model(a, out)
    by = {c["check"]: c for c in r["checks"]}
    for k in ("replay_pending_events_at_kill", "replay_old_process_gone_before_outage_end", "replay_events_delivered",
              "replay_counted_by_new_instance"):
        assert by[k]["ok"], (k, by[k], r["replay"])
    rp = r["replay"]
    assert rp["outage_started_at_sec"] < rp["killed_at_sec"] <= rp["outage_ended_at_sec"]
    assert rp["sink_rejected_requests"] > 0 and r["delivery"]["missing"] == 0 and rp["outbox_snapshot_read"]
    assert r["leftover_processes"] == 0 and r["stop_reason"] == "duration"
