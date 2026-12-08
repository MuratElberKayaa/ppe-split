"""FAZ 07-A performans ölçümü: FPS penceresi, kare muhasebesi (stride ile yük kaynaklı atlama ayrımı), yüzdelik
en az örnek kuralı, eksik/bozuk değerler, eskimiş zaman, yeniden başlatmada örnek kimliği, sınırlı bellek, kuyruk
derinliği, ölçüm kaynağı (origin), GPU yokken 'ölçülemedi' ve outbox teslim gecikmesi (canlı / replay / saat geri
gidişi). Model/GPU gerekmez; telemetri karar mantığına dokunmaz."""
import json
import time
from pathlib import Path

import numpy as np
import pytest

import outbox as ob
import perfstats as ps
import telemetry as tm


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def tel(cid="cam1", kind="file", fps=25.0, stride=2, clock=None, environ=None, **kw):
    c = clock or Clock()
    t = tm.CameraTelemetry(cid, clock=c, wall=lambda: 1.7e9, sample_resources=False, environ=environ or {}, **kw)
    t.run_started("r1", loop=1, source_kind=kind, fps=fps, width=128, height=72, vid_stride=stride)
    return t, c


IMG = np.random.default_rng(0).integers(0, 255, (72, 128, 3), dtype=np.uint8)


def feed(t, c, n, period, t0=0.0, stride=2, fps=25.0):
    for i in range(1, n + 1):
        c.t += period
        t.frame(t=t0 + i * stride / fps, frame=IMG, persons=[], statuses={}, stage_ms={})


# ---------------------------------------------------------------- yüzdelikler
def test_percentiles_require_minimum_samples_and_match_numpy():
    xs = [float(i) for i in range(1, 101)]                       # 100 örnek: p99 hesaplanabilir
    s = ps.summarize(xs)
    for q in (50, 95, 99):
        assert s[f"p{q}"] == pytest.approx(float(np.percentile(xs, q)), abs=1e-3)
    assert s["n"] == 100 and s["insufficient"] == []
    s = ps.summarize(xs[:19])                                    # 19 örnek: p95 ve p99 YOK (uydurma yok)
    assert s["p50"] is not None and s["p95"] is None and s["p99"] is None
    assert s["insufficient"] == ["p95", "p99"] and s["max"] == 19.0
    s = ps.summarize(xs[:4])                                     # 4 örnek: p50 de yok, max var
    assert s["p50"] is None and s["max"] == 4.0
    assert ps.summarize([])["n"] == 0 and ps.summarize([])["max"] is None


def test_missing_and_invalid_samples_are_ignored_not_zeroed():
    s = ps.summarize([None, float("nan"), float("inf"), True, "x", 5.0] + [5.0] * 4)
    assert s["n"] == 5 and s["p50"] == 5.0
    w = ps.Window(3)
    for v in (None, float("nan"), 1, 2, 3, 4):
        w.add(v)
    assert len(w) == 3 and w.total == 4 and w.summary()["window"] == 3


def test_histogram_buckets_are_upper_inclusive_and_thresholds_exact():
    h = ps.LatencyHistogram()
    for v in (0.2, 1.0, 1.01, 45.0, 45.01, 100.0, 9999.0, None, float("nan"), True, "x"):
        h.add(v)
    e = ps.HIST_EDGES_MS
    assert h.n == 7 and len(h.counts) == len(e) + 1 and h.max == 9999.0
    assert h.counts[0] == 2 and h.counts[e.index(2)] == 1             # 1.0 ilk kovada (<= 1), 1.01 (1, 2] kovasında
    assert h.counts[e.index(45)] == 1 and h.counts[e.index(50)] == 1 and h.counts[-1] == 1   # taşma kovası
    assert ps.hist_share_above(h.counts, 45) == pytest.approx(3 / 7)   # 45.0 dahil değil: sınır kesin
    assert ps.hist_share_above(h.counts, 100) == pytest.approx(1 / 7)
    assert ps.hist_share_above(h.counts, 44) == pytest.approx(4 / 7)   # sınır değil: içeren kova 'aşan' (üst sınır)
    assert ps.hist_share_above([0] * len(h.counts), 45) is None


def test_histogram_quantile_bounds_contain_true_percentile_and_need_samples():
    rng = np.random.default_rng(3)
    xs = list(rng.gamma(4.0, 8.0, 5000))
    h = ps.LatencyHistogram()
    for v in xs:
        h.add(v)
    for q in (50, 95, 99):
        lo, hi = ps.hist_quantile_bounds(h.counts, q)
        assert lo < float(np.percentile(xs, q, method="inverted_cdf")) <= hi
    few = ps.LatencyHistogram()
    for v in range(99):
        few.add(v)
    assert ps.hist_quantile_bounds(few.counts, 99) is None and ps.hist_quantile_bounds(few.counts, 95) is not None
    big = ps.LatencyHistogram()
    for _ in range(200):
        big.add(1e6)
    assert ps.hist_quantile_bounds(big.counts, 99) == (5000, None)    # taşma: üst sınır yok (uydurulmaz)


def test_telemetry_histogram_is_cumulative_beyond_window_and_exported():
    t, c = tel(window=50)
    for i in range(500):                                          # pencere 50; histogram 500'ün hepsini sayar
        t.timings_add({"frame_ms": 30.0, "inference_ms": 15.0 if i < 495 else 300.0, "render_ms": 4.0})
    t.frame(t=1.0, frame=IMG, persons=[], statuses={}, stage_ms={"preprocess_ms": 3.0})  # frame() yolu da sayılır
    p = t.snapshot(resources=False)["perf"]
    hist = p["latency_hist_ms"]
    assert hist["edges_ms"] == list(ps.HIST_EDGES_MS) and set(hist) >= {"frame_ms", "inference_ms", "preprocess_ms"}
    assert "render_ms" not in hist                                 # yalnız S9 aşamaları
    assert hist["frame_ms"]["n"] == 500 and hist["preprocess_ms"]["n"] == 1 and hist["inference_ms"]["max"] == 300.0
    assert ps.hist_share_above(hist["inference_ms"]["counts"], 100) == pytest.approx(5 / 500)
    assert p["latency_ms"]["frame_ms"]["n"] == 50                   # pencere değişmedi
    json.dumps(hist)                                               # sağlık dosyasına yazılabilir


def test_windows_are_bounded_over_long_runs():
    t, c = tel(window=50)
    feed(t, c, 5000, 0.08)
    for d in t.timings.values():
        assert d.maxlen == 50
    t.timings_add({"frame_ms": 1.0})
    assert len(t.timings["frame_ms"]) <= 50 and len(t.lag) <= 50
    assert len(t.fps_window.ts) <= t.fps_window.ts.maxlen and len(t.queue["depth"]) <= 50


# ---------------------------------------------------------------- FPS
def test_window_fps_matches_known_rate():
    t, c = tel(stride=2, fps=25.0)
    feed(t, c, 300, 0.08)                                        # 12.5 kare/sn, 24 sn
    p = t.snapshot(resources=False)["perf"]["fps"]
    assert p["processed_window"] == pytest.approx(12.5, rel=0.01)
    assert p["expected_processed"] == 12.5 and p["input_consumed_est"] == pytest.approx(25.0, rel=0.01)
    assert p["frames_in_window"] == pytest.approx(125, abs=1)


def test_window_fps_decays_when_stream_stalls_instead_of_freezing():
    t, c = tel()
    feed(t, c, 200, 0.1)
    c.t += 5.0                                                   # 5 sn kare yok
    mid = t.snapshot(resources=False)["perf"]["fps"]["processed_window"]
    assert 4.0 < mid < 6.0                                       # ~50 kare / ~10 sn
    c.t += 20.0
    assert t.snapshot(resources=False)["perf"]["fps"]["processed_window"] == 0.0


def test_fps_unknown_before_any_frame_and_reset_on_new_run():
    t, c = tel()
    assert t.snapshot(resources=False)["perf"]["fps"]["processed_window"] is None
    feed(t, c, 100, 0.1)
    c.t += 30.0                                                  # yeniden bağlanma beklemesi
    t.run_started("r2", loop=2, source_kind="file", fps=25.0, width=128, height=72, vid_stride=2)
    c.t += 0.5
    assert t.snapshot(resources=False)["perf"]["fps"]["processed_window"] is None   # yeni run, < 1 sn gözlem


def test_rate_window_ignores_backwards_timestamps():
    r = ps.RateWindow(10.0)
    for x in (1.0, 2.0, 1.5, 3.0):
        r.mark(x)
    assert list(r.ts) == [1.0, 2.0, 3.0]


# ---------------------------------------------------------------- kare muhasebesi
def test_stride_skips_are_separate_from_load_drops():
    t, c = tel(kind="file", stride=3)
    feed(t, c, 10, 0.1, stride=3)
    f = t.snapshot(resources=False)["perf"]["frames"]
    assert (f["processed"], f["source_consumed_est"], f["skipped_stride"]) == (10, 30, 20)
    assert f["dropped_load"] == 0 and f["dropped_load_basis"] == "file_loader_never_drops"
    t2, c2 = tel(kind="rtsp", stride=1)
    feed(t2, c2, 10, 0.1, stride=1)
    f2 = t2.snapshot(resources=False)["perf"]["frames"]
    assert f2["skipped_stride"] == 0
    assert f2["dropped_load"] is None and f2["dropped_load_basis"] == "not_observable_in_loader"   # 0 DEĞİL


def test_lag_basis_distinguishes_measured_file_timeline_from_estimated_stream():
    for kind, basis in (("file", "file_timeline"), ("rtsp", "nominal_fps_assumed"),
                        ("youtube", "nominal_fps_assumed"), ("synthetic", "synthetic_timeline")):
        t, c = tel(kind=kind)
        feed(t, c, 30, 0.08)
        assert t.snapshot(resources=False)["perf"]["lag_sec"]["basis"] == basis
        assert t.compact()["lag_basis"] == basis


def test_lag_accumulates_when_processing_is_slower_than_source():
    t, c = tel(stride=1, fps=25.0)
    feed(t, c, 250, 0.06, stride=1)                              # 16.7 kare/sn işleniyor, kaynak 25
    s = t.snapshot(resources=False)
    assert s["perf"]["lag_sec"]["current"] == pytest.approx(249 * (0.06 - 0.04), abs=0.01)
    assert "lagging" in s["flags"]


def test_queue_depth_and_mode():
    t, c = tel(kind="rtsp")
    t.set_queue_mode("stream_buffer", 30)
    for d in (0, 1, 5, 30, None):
        t.queue_depth(d)
    q = t.snapshot(resources=False)["perf"]["queue"]
    assert q["mode"] == "stream_buffer" and q["capacity"] == 30 and q["depth_max"] == 30 and q["depth"]["n"] == 4

    class DS:
        imgs = [[1, 2, 3]]

    class P:
        dataset = DS()

    class M:
        predictor = P()
    assert tm.loader_queue_depth(M()) == 3
    assert tm.loader_queue_depth(object()) is None


def test_stale_last_frame_is_reported_as_age_not_as_current_fps():
    t, c = tel()
    feed(t, c, 20, 0.1)
    c.t += 12.0
    s = t.snapshot(resources=False)
    assert s["last_frame_age_sec"] == pytest.approx(12.0) and "stalled" in s["flags"]
    assert s["perf"]["last_frame_at"] is not None


# ---------------------------------------------------------------- kimlik / kaynak / restart
def test_each_process_instance_has_new_identity_and_fresh_counters():
    a, ca = tel("camX")
    feed(a, ca, 50, 0.1)
    b, cb = tel("camX")                                          # yeniden başlatılan işçi: yeni nesne
    sa, sb = a.snapshot(resources=False)["perf"], b.snapshot(resources=False)["perf"]
    assert sa["instance_id"] != sb["instance_id"]
    assert sa["frames"]["processed"] == 50 and sb["frames"]["processed"] == 0


def test_origin_marks_synthetic_and_benchmark_and_rejects_garbage():
    assert tm.perf_origin({}) == ("production", None)
    assert tm.perf_origin({"PPE_PERF_ORIGIN": "synthetic"}) == ("synthetic", None)
    assert tm.perf_origin({"PPE_BENCH_PROFILE": "B2-model"}) == ("benchmark", "B2-model")
    assert tm.perf_origin({"PPE_PERF_ORIGIN": "prod;rm", "PPE_BENCH_PROFILE": "rtsp://u:p@x"}) == ("production", None)
    t, _ = tel(environ={"PPE_PERF_ORIGIN": "synthetic", "PPE_BENCH_PROFILE": "A-steady"})
    s = t.snapshot(resources=False)
    assert s["perf"]["origin"] == "synthetic" and t.compact()["origin"] == "synthetic"


def test_perf_block_contains_no_source_or_secret():
    t, c = tel(kind="rtsp")
    t.open_failed("rtsp://admin:S3cr3t@10.0.0.5/stream")       # serbest metin perf bloğuna girmez
    feed(t, c, 10, 0.1)
    blob = json.dumps(t.snapshot(resources=False)["perf"]) + json.dumps(t.compact())
    assert "S3cr3t" not in blob and "rtsp://" not in blob and "10.0.0.5" not in blob


def test_resources_without_cuda_device_report_status_not_zero():
    r = tm._Resources("cpu").sample()
    assert r["gpu_status"] == "not_cuda_device"
    assert r["gpu_util_percent"] is None and r["gpu_mem_used_mb"] is None


def test_resources_nvml_error_is_reported(monkeypatch):
    res = tm._Resources("cpu")
    res.gpu_index = 0

    class NV:
        @staticmethod
        def nvmlDeviceGetUtilizationRates(h):
            raise RuntimeError("NVML_ERROR_GPU_IS_LOST")
    res.nvml = (NV, object())
    r = res.sample()
    assert r["gpu_status"] == "nvml_error" and r["gpu_util_percent"] is None


def test_frame_cost_of_new_metrics_is_small():
    """Yeni ölçümler kare döngüsünü belirgin yavaşlatmamalı: kare başına telemetri maliyeti < 1 ms (1080p kare)."""
    t, c = tel()
    big = np.random.default_rng(1).integers(0, 255, (1080, 1920, 3), dtype=np.uint8)
    n = 300
    t0 = time.perf_counter()
    for i in range(1, n + 1):
        c.t += 0.08
        t.frame(t=i * 0.08, frame=big, persons=[], statuses={}, stage_ms={})
        t.queue_depth(3)
        t.timings_add({"frame_ms": 50.0, "source_wait_ms": 4.0, "decision_ms": 0.1})
    per = (time.perf_counter() - t0) / n * 1e3
    assert per < 1.0, per


# ---------------------------------------------------------------- outbox teslim gecikmesi
class _Resp:
    def __init__(self, status):
        self.status_code, self.headers = status, {}


class _Sess:
    def __init__(self, status=200):
        self.headers, self.status, self.calls = {}, status, 0

    def post(self, url, timeout=None, **kw):
        self.calls += 1
        return _Resp(self.status)


def _ev(i, run="r1"):
    return {"event_id": f"e{i}", "run_id": run, "incident_id": f"i{i}", "camera_id": "camL", "type": "start", "t": i}


def test_delivery_latency_split_live_vs_replay(tmp_path):
    p = tmp_path / "camL.sqlite"
    o1 = ob.Outbox(p, "camL")
    o1.put_events([_ev(1), _ev(2)])                              # önceki süreçte yazılmış (teslim edilmemiş)
    o1.close()
    o2 = ob.Outbox(p, "camL")
    s = ob.DurableSender("camL", "L", "http://dash.invalid", "", o2, session=_Sess(), log=lambda m: None)
    s._persist_now("events", [_ev(3)])                           # bu süreçte yazıldı
    s._deliver(o2.head(10, 10**9))
    lat = s.latency_stats()
    assert lat["delivery_replay_ms"]["n"] == 2 and lat["delivery_live_ms"]["n"] == 1
    assert lat["ack_ms"]["n"] == 1 and lat["persist_ms"]["n"] == 1 and lat["clock_anomalies"] == 0
    assert lat["clock"] == "host_wall_clock_same_machine"
    st = s.snapshot_stats()
    assert "latency" in st and st["pending_count"] == 0
    o2.close()


def test_delivery_latency_clock_going_backwards_is_counted_not_recorded(tmp_path):
    o = ob.Outbox(tmp_path / "camL.sqlite", "camL")
    s = ob.DurableSender("camL", "L", "http://dash.invalid", "", o, session=_Sess(), log=lambda m: None)
    s._persist_now("events", [_ev(1)])
    rows = o.head(10, 10**9)
    rows[0]["created_at"] = time.time() + 3600                   # saat geri alındı (NTP vb.)
    s._deliver(rows)
    lat = s.latency_stats()
    assert lat["clock_anomalies"] == 1 and lat["delivery_live_ms"]["n"] == 0
    o.close()


def test_failed_delivery_records_no_latency_and_keeps_events(tmp_path):
    o = ob.Outbox(tmp_path / "camL.sqlite", "camL")
    s = ob.DurableSender("camL", "L", "http://dash.invalid", "", o, session=_Sess(503), log=lambda m: None)
    s._persist_now("events", [_ev(1)])
    s._deliver(o.head(10, 10**9))
    lat = s.latency_stats()
    assert lat["delivery_live_ms"]["n"] == 0 and lat["ack_ms"]["n"] == 0
    assert o.metrics()["pending_count"] == 1                     # outbox bütünlüğü: düşürme yok
    o.close()


def test_outbox_head_rows_carry_created_at_without_changing_body(tmp_path):
    o = ob.Outbox(tmp_path / "camL.sqlite", "camL")
    o.put_events([_ev(1)])
    r = o.head(10, 10**9)[0]
    assert isinstance(r["created_at"], float) and json.loads(r["body"])["event_id"] == "e1"
    assert ob._digest(r["body"]) == r["sha256"]
    o.close()


def test_status_file_latency_is_bounded_and_secret_free(tmp_path):
    o = ob.Outbox(tmp_path / "camL.sqlite", "camL")
    s = ob.DurableSender("camL", "L", "http://u:S3cr3t@dash.invalid", "tok-S3cr3t", o, session=_Sess(),
                         status_path=tmp_path / "camL.status.json", log=lambda m: None)
    for i in range(700):
        s._persist_now("events", [_ev(i)])
    while o.head(50, 10**9):
        s._deliver(o.head(50, 10**9))
    s._write_status(force=True)
    doc = json.loads(Path(tmp_path / "camL.status.json").read_text(encoding="utf-8"))
    lat = doc["latency"]
    assert lat["persist_ms"]["n"] == 512 and lat["persist_ms"]["total"] == 700
    assert lat["delivery_live_ms"]["n"] == 512 and lat["delivery_live_ms"]["p99"] is not None
    assert "S3cr3t" not in json.dumps(doc)
    o.close()
