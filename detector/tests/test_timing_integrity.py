"""FAZ 07-A.2 zamanlama bütünlüğü ve tespit güvenliği (model/GPU yok).

Kaynak PTS doğrulama + göreli varış gecikmesi (SourceClock), mutlak çekim gecikmesinin her zaman UNKNOWN kalması,
biçim değişimi, duvar saati sıçraması, sıralı kuyruk birikme alt sınırı, ağır kare düşmesinde 'değerlendirilmedi'
(ANALIZ) güvenliği, kimlik değişimi / kısa kaybolma / yeniden bağlanma / sıra dışı zaman, donmuş görüntü ve
supervisor'ın bu bayraklarla yeniden başlatma yapmaması."""
import math
import threading
import time
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

import detector as d
import framesource as fs
import ppe_core as core
import protocol
import telemetry
from tests.test_frame_freshness import (FPS, H, PERSON, VEST, W, FreshModel, RecSender, _Boxes, frame_img,
                                        no_helmet)


# ---------------------------------------------------------------- SourceClock (PTS)
@pytest.mark.parametrize("bad", [None, float("nan"), -7.686e15, 1e12, True, "12", -1.0])
def test_invalid_pts_is_unknown_never_zero(bad):
    c = fs.SourceClock(25.0)
    assert c.observe(1.0, bad) is None and c.quality == "unavailable" and c.counters["pts_invalid"] == 1


def test_steady_pts_gives_zero_excess_and_source_quality():
    c = fs.SourceClock(25.0)
    ex = [c.observe(10.0 + i * 0.04 + 0.3, i * 40.0) for i in range(30)]   # sabit 0.3 sn taşıma
    assert max(ex) < 1e-9 and c.quality == "source_pts" and c.counters["pts_gap_frames"] == 0


def test_constant_network_delay_is_invisible_lower_bound_only():
    """Sabit 1.5 sn ağ gecikmesi: göreli ölçü 0 gösterir — mutlak gecikme bilinemez (UNKNOWN), 'taze' iddia edilmez."""
    c = fs.SourceClock(25.0)
    ex = [c.observe(i * 0.04 + 1.5, i * 40.0) for i in range(200)]
    assert max(ex) < 1e-9


def test_burst_after_network_hold_measures_true_extra_delay():
    """Kareler 2 sn ağda bekleyip topluca geldi: en eski bekleyen karenin ek gecikmesi ~2 sn ölçülür (gerçek değer)."""
    c = fs.SourceClock(25.0)
    for i in range(100):                                       # 0-4 sn normal (taşıma 0.1 sn)
        c.observe(i * 0.04 + 0.1, i * 40.0)
    burst = [c.observe(6.1 + k * 0.001, (100 + k) * 40.0) for k in range(50)]   # 4-6 sn arası kareler 6.1'de
    truth = [(6.1 + k * 0.001) - (100 + k) * 0.04 - 0.1 for k in range(50)]
    assert max(abs(a - b) for a, b in zip(burst, truth)) < 1e-6
    assert burst[0] == pytest.approx(2.0, abs=0.01) and burst[-1] < 0.1


@pytest.mark.parametrize("jump", [-400.0, -40.0, 0.0, 10_000.0])   # negatif PTS ayrıca 'geçersiz' (yukarıda)
def test_pts_backwards_repeat_or_forward_jump_resets_without_negative(jump):
    c = fs.SourceClock(25.0)
    for i in range(20):
        c.observe(i * 0.04, i * 40.0)
    e = c.observe(20 * 0.04, 19 * 40.0 + jump)
    assert c.counters["pts_resets"] == 1 and e == 0.0 and c.quality == "unreliable"
    for i in range(1, 15):
        assert c.observe(20 * 0.04 + i * 0.04, 19 * 40.0 + jump + i * 40.0) >= 0.0
    assert c.quality == "source_pts"


def test_source_clock_drift_is_bounded_by_window():
    """Kaynak saati %1 yavaş (host−pts sürekli artar): pencere minimumu sayesinde hata ≤ kayma × pencere (0.3 sn)."""
    c = fs.SourceClock(25.0, window_sec=30.0)
    ex = [c.observe(i * 0.04, i * 40.0 * 0.99) for i in range(25 * 180)]   # 3 dakika
    assert max(ex) <= 30.0 * 0.01 + 0.01 and ex[-1] > 0.25


def test_pts_gaps_count_upstream_missing_frames():
    c = fs.SourceClock(25.0)
    n = 0
    for i in range(1, 101):
        if i % 10 == 0:
            continue                                           # kaynak her 10. kareyi atar
        c.observe(i * 0.04, i * 40.0)
        n += 1
    assert c.counters["pts_gap_frames"] == 10 - 1             # son atlanan (100) sonrası kare yok


def test_invalid_then_valid_does_not_reuse_old_baseline():
    c = fs.SourceClock(25.0)
    for i in range(10):
        c.observe(i * 0.04, i * 40.0)
    c.observe(0.5, None)
    assert c.observe(10.0, 400.0) == 0.0                      # yeni baz; eski minimumla karşılaştırılmaz


# ---------------------------------------------------------------- okuyucu: PTS, biçim değişimi, saat sıçraması
class PtsCap:
    def __init__(self, n=60, shapes=None, pts=None, period=0.0):
        self.n, self.i, self.shapes, self.pts, self.period = n, 0, shapes or {}, pts, period

    def isOpened(self):
        return True

    def grab(self):
        if self.period:
            time.sleep(self.period)
        if self.i >= self.n:
            return False
        self.i += 1
        return True

    def get(self, prop):
        assert prop == fs.CAP_PROP_POS_MSEC
        return self.pts(self.i) if self.pts else (self.i - 1) * 40.0

    def retrieve(self):
        h, w = self.shapes.get(self.i, (36, 64))
        return True, np.zeros((h, w, 3), np.uint8)

    def release(self):
        pass


def test_reader_propagates_pts_and_excess_and_marks_capture_unknown():
    r = fs.LiveFrameReader(PtsCap(30), capacity=50, max_age_sec=60, fps=25.0).start()
    got = list(r.frames())
    assert len(got) == 30 and all(p.src_pts_ms is not None and p.arrival_excess is not None for p in got)
    m = got[0].meta()
    assert m["capture_time"] is None and m["capture_time_basis"] == "unknown_no_device_timestamp"
    st = r.stats()
    assert st["pts_quality"] == "source_pts" and st["pts_valid"] == 30


def test_reader_without_pts_support_reports_unavailable():
    r = fs.LiveFrameReader(PtsCap(15, pts=lambda i: -7.686e15), capacity=50, max_age_sec=60, fps=25.0).start()
    got = list(r.frames())
    assert all(p.src_pts_ms is None and p.arrival_excess is None for p in got)
    assert r.stats()["pts_quality"] == "unavailable"


def test_resolution_change_ends_run_and_is_counted():
    r = fs.LiveFrameReader(PtsCap(40, shapes={21: (72, 128)}), capacity=50, max_age_sec=60).start()
    got = list(r.frames())
    assert len(got) == 20 and {p.image.shape for p in got} == {(36, 64, 3)}   # yeni boyutlu kare işlenmez
    assert r.end_reason == "format_changed" and r.stats()["format_changes"] == 1


def test_wall_clock_jump_changes_observation_time_but_not_ages():
    walls = iter([1_700_000_000.0 + i * 0.04 + (3600.0 if i >= 10 else 0.0) for i in range(100)])
    r = fs.LiveFrameReader(PtsCap(20), capacity=50, max_age_sec=60, wall=lambda: next(walls)).start()
    got = list(r.frames())
    reads = [p.read_mono for p in got]
    assert all(b >= a for a, b in zip(reads, reads[1:]))       # monotonic süreler etkilenmez
    assert got[10].read_wall - got[9].read_wall > 3599          # gözlem anı duvar saatini izler (occurred_at)
    tel = telemetry.CameraTelemetry("c", sample_resources=False)
    tel.run_started("r", loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=1)
    tel.set_frame_policy("fresh", "fresh", "live_source", fs.policy_config({"LIVE_FRAME_POLICY": "fresh"}))
    for p in got:
        a = tel.fresh_result(read_mono=p.read_mono, deq_mono=p.deq_mono, done_mono=p.read_mono + 0.02)
        assert a == pytest.approx(0.02)


# ---------------------------------------------------------------- telemetri semantiği
def _tel(**kw):
    t = telemetry.CameraTelemetry("cam1", sample_resources=False, **kw)
    return t


def test_capture_latency_is_always_unknown():
    for pol, kind in (("fifo", "rtsp"), ("fresh", "rtsp"), ("fifo", "file")):
        t = _tel()
        t.run_started("r", loop=1, source_kind=kind, fps=25, width=4, height=4, vid_stride=1)
        t.set_frame_policy(pol, pol, "x", fs.policy_config({"LIVE_FRAME_POLICY": pol}))
        f = t.snapshot(resources=False)["perf"]["freshness"]
        assert f["capture_latency"] == "unknown" and f["capture_latency_basis"] == "no_device_capture_timestamp"


def test_source_timing_and_upstream_drops_only_with_valid_pts():
    t = _tel()
    t.run_started("r", loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=1)
    t.set_frame_policy("fresh", "fresh", "live_source", fs.policy_config({"LIVE_FRAME_POLICY": "fresh"}))
    stats = {"frames_decoded": 10, "pts_gap_frames": 3, "pts_quality": "unavailable"}
    t.attach_reader(SimpleNamespace(stats=lambda: dict(stats)))
    t.fresh_result(read_mono=0.0, deq_mono=0.0, done_mono=0.05, arrival_excess=None)
    p = t.snapshot(resources=False)["perf"]
    assert p["accounting"]["upstream_drops"] is None and p["freshness"]["source_timing"]["pts_quality"] == "unavailable"
    assert p["freshness"]["source_timing"]["current_arrival_excess_sec"] is None
    assert t.compact()["source_timestamp"] == "none" and t.compact()["arrival_delay_sec"] is None
    stats["pts_quality"] = "source_pts"
    t.fresh_result(read_mono=1.0, deq_mono=1.0, done_mono=1.05, arrival_excess=0.2)
    p = t.snapshot(resources=False)["perf"]
    assert p["accounting"]["upstream_drops"] == 3 and p["accounting"]["upstream_drops_basis"] == \
        "source_pts_gaps_lower_bound"
    assert t.compact()["source_timestamp"] == "pts" and t.compact()["arrival_delay_sec"] == 0.2


def test_late_arrival_raises_stale_flag_even_if_host_age_small():
    t = _tel()
    t.run_started("r", loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=1)
    t.set_frame_policy("fresh", "fresh", "live_source", fs.policy_config({"LIVE_FRAME_POLICY": "fresh"}))
    t.fresh_result(read_mono=0.0, deq_mono=0.0, done_mono=0.05, arrival_excess=0.1)
    assert "stale_frames" not in t.snapshot(resources=False)["flags"]
    t.fresh_result(read_mono=1.0, deq_mono=1.0, done_mono=1.05, arrival_excess=1.8)   # ağda 1.8 sn gecikmiş
    assert "stale_frames" in t.snapshot(resources=False)["flags"]


def test_negative_durations_are_clamped_and_not_counted():
    t = _tel()
    t.run_started("r", loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=1)
    t.set_frame_policy("fresh", "fresh", "live_source", fs.policy_config({"LIVE_FRAME_POLICY": "fresh"}))
    assert t.fresh_result(read_mono=5.0, deq_mono=4.0, done_mono=4.9) == 0.0
    t.fresh_result(read_mono=4.0, deq_mono=4.0, done_mono=4.1)            # sıra dışı okuma zamanı
    f = t.snapshot(resources=False)["perf"]["freshness"]
    assert f["discontinuities"] == 0 and f["max_gap_sec"] == 0.0 and f["age_at_dequeue_sec"]["max"] == 0.0


def test_fifo_backlog_lower_bound_and_format_change_counter():
    t = _tel()
    t.run_started("r", loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=2)
    t.set_frame_policy("fifo", "fifo", "configured_fifo")
    t.set_queue_mode("stream_buffer", 30)
    for dep in (3, 30, 30):
        t.queue_depth(dep)
    c = t.compact()
    assert c["queue_backlog_min_sec"] == pytest.approx(30 * 2 / 25) and c["frame_age_sec"] is None
    t.format_change((720, 1280))
    t.format_change((720, 1280))                               # aynı yeni boyut: tek değişim
    t.format_change((360, 640))
    assert t.snapshot(resources=False)["perf"]["accounting"]["format_changes"] == 2
    tf = _tel()
    tf.run_started("r", loop=1, source_kind="file", fps=25, width=4, height=4, vid_stride=1)
    tf.set_queue_mode("file_sync", None)
    assert tf.compact()["queue_backlog_min_sec"] is None


def test_repeated_identical_frames_flag_frozen():
    clk = [0.0]
    t = telemetry.CameraTelemetry("cam1", sample_resources=False, clock=lambda: clk[0])
    t.run_started("r", loop=1, source_kind="rtsp", fps=25, width=64, height=36, vid_stride=1)
    img = (np.arange(64 * 36 * 3, dtype=np.uint8).reshape(36, 64, 3))
    for i in range(300):                                       # 12 sn aynı kare
        clk[0] = i * 0.04
        t.frame(t=clk[0], frame=img, persons=[], statuses={}, stage_ms={})
    assert "frozen" in t.snapshot(resources=False)["flags"]


# ---------------------------------------------------------------- run_once: biçim değişimi, ağır düşme güvenliği
class ShapeCap:
    """İlk 30 kare 640x480, sonra 1280x720 (kamera ayarı değişti)."""

    def __init__(self, src):
        self.i, self.next = 0, time.perf_counter()

    def get(self, prop):
        return {cv2.CAP_PROP_FPS: FPS, cv2.CAP_PROP_FRAME_WIDTH: W, cv2.CAP_PROP_FRAME_HEIGHT: H}.get(prop, 0)

    def isOpened(self):
        return True

    def grab(self):
        self.next += 1 / FPS
        dl = self.next - time.perf_counter()
        if dl > 0:
            time.sleep(dl)
        self.i += 1
        return self.i <= 60

    def retrieve(self):
        img = frame_img(self.i)
        return True, (img if self.i <= 30 else cv2.resize(img, (1280, 720)))

    def release(self):
        pass


@pytest.fixture
def fresh_cfg(monkeypatch):
    monkeypatch.setattr(d, "VID_STRIDE", 1)
    monkeypatch.setattr(d, "LIVE_CFG", fs.policy_config({"LIVE_FRAME_POLICY": "fresh"}))


def _run(model, cid, cap_cls, monkeypatch):
    monkeypatch.setattr(d.cv2, "VideoCapture", cap_cls)
    s = RecSender()
    telemetry._REGISTRY.pop(cid, None)
    d.run_once(model, cid, "Giriş", "rtsp://10.0.0.9/s", s, 1)
    return s, telemetry.for_camera(cid)


def test_run_once_format_change_ends_run_with_enum_safe_reason(fresh_cfg, monkeypatch):
    m = FreshModel(no_helmet, infer_sec=0.0)
    s, tel = _run(m, "camFmt", ShapeCap, monkeypatch)
    rep = s.reports[0]
    assert (rep["run_status"], rep["end_reason"]) == ("disconnected", "source_lost")   # dashboard sözlüğünde
    assert all(f["meta"]["width"] == W for f in s.frames) and max(m.seen) <= 30
    assert tel.snapshot(resources=False)["perf"]["accounting"]["format_changes"] == 1


class SlowCap:
    def __init__(self, src, n=250):
        self.n, self.i, self.next = n, 0, time.perf_counter()

    def get(self, prop):
        return {cv2.CAP_PROP_FPS: FPS, cv2.CAP_PROP_FRAME_WIDTH: W, cv2.CAP_PROP_FRAME_HEIGHT: H}.get(prop, 0)

    def isOpened(self):
        return True

    def grab(self):
        self.next += 1 / FPS
        dl = self.next - time.perf_counter()
        if dl > 0:
            time.sleep(dl)
        self.i += 1
        return self.i <= self.n

    def retrieve(self):
        return True, frame_img(self.i)

    def release(self):
        pass


def test_heavy_drops_leave_person_unevaluated_never_compliant(fresh_cfg, monkeypatch):
    """Kapasite çok düşük (~1.6 kare/sn): 4 sn pencerede MIN_OBS (8) güvenilir gözlem birikemez. Kişi ANALIZ kalır;
    karar (UYGUN/IHLAL) YALNIZ son WINDOW_SEC içinde en az MIN_OBS gerçekten işlenmiş kare varsa görülür (akış sonunda
    kuyruktaki son kareler art arda işlenince bu koşul gerçekten oluşabilir — kural doğru uygulanıyor); olay yok;
    rapordaki gözlem sayısı işlenen kareyi aşmaz (atlanan kareler değerlendirilmiş sayılmaz)."""
    helmet_ok = lambda i: [(core.CLASS_PERSON, PERSON, 0.9, 1), (core.CLASS_HELMET, (130, 90, 170, 130), 0.9, 901),
                           (core.CLASS_VEST, VEST, 0.9, 951)]
    m = FreshModel(helmet_ok, infer_sec=0.6)
    s, tel = _run(m, "camSlow", SlowCap, monkeypatch)
    assert m.calls < 25 and s.events == []
    ts = [f["summary"]["t"] for f in s.frames]
    for k, f in enumerate(s.frames):
        if f["summary"]["ok"] or f["summary"]["viol"]:
            in_window = sum(1 for j in range(k + 1) if ts[k] - ts[j] <= core.WINDOW_SEC + 0.1)
            assert in_window >= core.MIN_OBS, (k, ts[:k + 1])
    assert sum(1 for f in s.frames if f["summary"]["analyzing"] == 1) >= len(s.frames) - 3
    assert all(r["n"] <= m.calls for r in s.reports[0]["report"])
    snap = tel.snapshot(resources=False)
    assert snap["coverage"]["track_frames_analyzing"] >= snap["coverage"]["track_frames"] - 3 > 0
    assert ts == sorted(ts)                                    # karar saati geri gitmez


def test_fifo_path_counts_resolution_change_without_changing_behaviour(monkeypatch):
    monkeypatch.setattr(d, "VID_STRIDE", 1)

    class Cap:
        def __init__(self, src):
            pass

        def get(self, prop):
            return {cv2.CAP_PROP_FPS: FPS, cv2.CAP_PROP_FRAME_WIDTH: W, cv2.CAP_PROP_FRAME_HEIGHT: H}.get(prop, 0)

        def release(self):
            pass

    class M:
        names, predictor = {6: "Person"}, None

        def track(self, **kw):
            for i in range(1, 21):
                img = frame_img(i) if i <= 10 else cv2.resize(frame_img(i), (1280, 720))
                yield SimpleNamespace(orig_img=img, boxes=None, speed={})
    s, tel = _run(M(), "camFifoFmt", Cap, monkeypatch)
    assert len(s.frames) == 20                                 # sıralı yol işlemeye devam eder (davranış aynı)
    assert tel.snapshot(resources=False)["perf"]["accounting"]["format_changes"] == 1


# ---------------------------------------------------------------- PPEMonitor / IncidentTracker (gerçek)
HELMET = (130, 90, 170, 130)


def _step(m, tr, t, pid, helmet, events):
    st, ev = m.update(t, (W, H), [(pid, PERSON, 0.9)], {pid: HELMET} if helmet else {}, {pid: VEST})
    for e in ev:
        events.append(protocol.enrich_event(e, run_id="r", camera_id="c", tracker=tr))
    tr.sweep(m.state.keys(), t)
    return st


def test_id_change_does_not_carry_ppe_evidence_to_new_identity():
    """Baretli kişi (pid 1) 4 sn izlenir; tracker kimliği değişir (pid 2) ve kişi artık baretsiz. pid 2'nin kararı
    yalnız kendi gözlemlerine dayanır: ilk MIN_SPAN boyunca ANALIZ, sonra ihlal. pid 1'in baret kanıtı taşınmaz."""
    m, tr, evs = core.PPEMonitor(), protocol.IncidentTracker(), []
    for i in range(1, 41):
        _step(m, tr, i * 0.1, 1, True, evs)
    first2 = None
    for i in range(41, 120):
        st = _step(m, tr, i * 0.1, 2, False, evs)
        first2 = first2 or i * 0.1
        if i * 0.1 - first2 < core.MIN_SPAN_SEC:
            assert st[2][0] == "ANALIZ"
    starts = [e for e in evs if e["type"] == "start"]
    assert len(starts) == 1 and starts[0]["pid"] == 2
    assert starts[0]["t"] >= round(first2 + core.MIN_SPAN_SEC, 1) - 0.05
    assert not [e for e in evs if e["pid"] == 1]               # pid 1 için olay yok (uyumluydu)


def test_short_disappearance_keeps_same_incident_long_gap_closes_without_fake_end():
    m, tr, evs = core.PPEMonitor(), protocol.IncidentTracker(), []
    t = 0.0
    for _ in range(60):                                        # 6 sn baretsiz -> ihlal
        t += 0.1
        _step(m, tr, t, 1, False, evs)
    t += 3.0                                                   # 3 sn görünmedi (< STALE_SEC)
    for _ in range(30):
        t += 0.1
        _step(m, tr, t, 1, False, evs)
    incs = {e["incident_id"] for e in evs}
    assert [e["type"] for e in evs].count("start") == 1 and len(incs) == 1
    t += core.STALE_SEC + 1                                    # uzun kaybolma: PPEMonitor kişiyi unutur
    m.update(t, (W, H), [], {}, {})
    tr.sweep(m.state.keys(), t)
    assert [e["type"] for e in evs].count("end") == 0 and tr.unclosed[-1]["reason"] == "stale"


def test_reconnect_starts_new_run_scoped_incident_and_lists_previous_as_unclosed():
    """Kopma = yeni run: incident durumu run'a özeldir. Süren ihlal yeni run'da yeni incident olur; önceki incident
    run sonunda 'run_end' ile kapatılmış listelenir (sahte end üretilmez). Dashboard'da iki incident görünür —
    bilinen sınır (rapor §5), karar mantığı değişmedi."""
    ids = []
    for run in ("r1", "r2"):
        m, tr, evs = core.PPEMonitor(), protocol.IncidentTracker(), []
        for i in range(1, 61):
            _step(m, tr, i * 0.1, 1, False, evs)
        tr.close_all("run_end", 6.0)
        ids.append({e["incident_id"] for e in evs})
        assert tr.unclosed[-1]["reason"] == "run_end" and "end" not in [e["type"] for e in evs]
    assert ids[0].isdisjoint(ids[1])


def test_out_of_order_time_never_crashes_or_creates_events():
    m = core.PPEMonitor()
    for t in [5.0, 4.0, 3.0, 2.5, 6.0, 1.0]:
        st, ev = m.update(t, (W, H), [(1, PERSON, 0.9)], {}, {1: VEST})
        assert ev == [] and st[1][0] == "ANALIZ"


# ---------------------------------------------------------------- supervisor: yeni bayraklar yeniden başlatma yapmaz
def test_freshness_flags_never_trigger_restart_or_affect_other_camera(tmp_path):
    from tests.test_supervisor_health import Env
    e = Env(tmp_path, cams=("camA", "camB"))
    e.manifest()
    e.health("camA", flags=("stale_frames", "frames_dropped", "frozen"))
    e.health("camB", pid=3333)
    r = e.ev(20.0)
    assert r["action"] is None and r["detected"] is None
    assert r["cameras"]["camA"]["severity"] == "degraded" and r["cameras"]["camB"]["severity"] == "ok"
