"""FAZ 07-A.1 canlı kare tazeliği ve geri basınç: framesource (kuyruk/okuyucu), politika ve kaynak türü yalıtımı,
telemetri muhasebesi + bayraklar, run_once 'fresh' yolu (sahte YOLO + gerçek PPEMonitor/IncidentTracker), PPE karar
saati, olay gözlem zamanı, snapshot bütünlüğü ve GERÇEK ByteTrack'in kare atlamaya tepkisi. GPU/model gerekmez."""
import base64
import json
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


# ---------------------------------------------------------------- yardımcılar
class Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


def pkt(seq, read, clock_wall=1_700_000_000.0):
    return fs.FramePacket(seq, np.zeros((2, 2, 3), np.uint8), read, clock_wall + read)


class ListCap:
    """grab/retrieve/release; items: 'ok' | 'bad' (retrieve hatası) | 'eof' (grab False). period: grab arası uyku."""

    def __init__(self, items, period=0.0, img=None):
        self.items, self.i, self.period = list(items), 0, period
        self.img = np.zeros((4, 4, 3), np.uint8) if img is None else img
        self.released = threading.Event()
        self.cur = None

    def isOpened(self):
        return True

    def grab(self):
        if self.period:
            time.sleep(self.period)
        if self.i >= len(self.items) or self.items[self.i] == "eof":
            return False
        self.cur = self.items[self.i]
        self.i += 1
        return True

    def retrieve(self):
        if self.cur == "bad":
            return False, None
        return True, self.img.copy()

    def release(self):
        self.released.set()


# ---------------------------------------------------------------- yapılandırma + kaynak türü yalıtımı
def test_default_policy_is_fifo_and_invalid_values_fall_back_safely():
    assert fs.policy_config({})["policy"] == "fifo"
    c = fs.policy_config({"LIVE_FRAME_POLICY": "aggressive", "LIVE_QUEUE_CAPACITY": "0",
                          "LIVE_MAX_FRAME_AGE_SEC": "abc"})
    assert c["policy"] == "fifo" and c["capacity"] == 2 and c["max_age_sec"] == 1.0
    assert set(c["warnings"]) == {"LIVE_FRAME_POLICY_invalid", "LIVE_QUEUE_CAPACITY_out_of_range",
                                  "LIVE_MAX_FRAME_AGE_SEC_invalid"}
    c = fs.policy_config({"LIVE_FRAME_POLICY": " FRESH ", "LIVE_QUEUE_CAPACITY": "3", "LIVE_MAX_FRAME_AGE_SEC": "0.5"})
    assert (c["policy"], c["capacity"], c["max_age_sec"], c["warnings"]) == ("fresh", 3, 0.5, [])


@pytest.mark.parametrize("kind,is_file,expect", [
    ("rtsp", False, ("fresh", "live_source")),
    ("webcam", False, ("fresh", "live_source")),
    ("file", True, ("fifo", "file_source_keeps_all_frames")),
    ("youtube", False, ("fifo", "source_kind_not_certainly_live")),     # VOD olabilir: kare atma yok
    ("other", False, ("fifo", "source_kind_not_certainly_live")),       # http(s) dosya/akış belirsiz
    (None, False, ("fifo", "source_kind_not_certainly_live")),
])
def test_fresh_only_for_certainly_live_sources(kind, is_file, expect):
    cfg = fs.policy_config({"LIVE_FRAME_POLICY": "fresh"})
    assert fs.effective_policy(cfg, kind, is_file) == expect
    assert fs.effective_policy(fs.policy_config({}), kind, is_file) == ("fifo", "configured_fifo")


def test_detector_default_config_is_fifo():
    assert d.LIVE_CFG["policy"] == "fifo"                      # üretim varsayılanı değişmedi


# ---------------------------------------------------------------- kuyruk
def test_queue_drops_oldest_and_counts_overflow():
    clk = Clock()
    q = fs.FreshFrameQueue(2, 1.0, clock=clk)
    for i in range(1, 6):
        q.put(pkt(i, clk.t))
    assert q.counters["queue_overflow"] == 3 and q.depth() == 2 and q.max_depth == 2
    assert [q.get(0).seq, q.get(0).seq] == [4, 5]              # en yeniler kaldı, sıra korunur
    assert q.get(0) is None                                    # boş: zaman aşımı


def test_queue_stale_gate_drops_before_inference_and_measures():
    clk = Clock()
    q = fs.FreshFrameQueue(5, 1.0, clock=clk)
    q.put(pkt(1, 100.0))
    q.put(pkt(2, 100.5))
    clk.t = 101.2                                              # 1: 1.2 sn (bayat), 2: 0.7 sn
    p = q.get(0)
    assert p.seq == 2 and p.deq_mono == 101.2 and abs(p.age(clk.t) - 0.7) < 1e-9 and p.depth_at_deq == 0
    assert q.counters["stale"] == 1 and q.stale_age_max == pytest.approx(1.2)


def test_queue_close_returns_end_after_draining():
    q = fs.FreshFrameQueue(2, 10.0)
    q.put(pkt(1, time.perf_counter()))
    q.close()
    assert q.get(0).seq == 1 and q.get(0) is fs.FreshFrameQueue.END


def test_backpressure_duration_joins_continuous_drops_only():
    clk = Clock(0.0)
    q = fs.FreshFrameQueue(1, 100.0, clock=clk)
    for t in (0.0, 0.1, 0.2, 0.3):                             # 3 düşme, aralar 0.1 -> 0.2 sn
        clk.t = t
        q.put(pkt(int(t * 10), t))
    assert q.counters["queue_overflow"] == 3 and q.backpressure_sec == pytest.approx(0.2)
    clk.t = 5.0
    q.put(pkt(50, 5.0))                                        # 4.7 sn sonra: yeni dönem, süre eklenmez
    assert q.backpressure_sec == pytest.approx(0.2) and q.backpressure_active(5.0)
    assert not q.backpressure_active(6.5)


# ---------------------------------------------------------------- okuyucu
def test_reader_counts_stride_decode_failures_and_ends_without_black_frames():
    cap = ListCap(["ok", "ok", "bad", "ok", "ok", "ok", "eof"])
    r = fs.LiveFrameReader(cap, stride=2, capacity=10, max_age_sec=60, camera_id="cam1", session_id="run-1",
                           instance_id="abc", source_kind="rtsp").start()
    got = list(r.frames())
    r.close()
    st = r.stats()
    # seq 1..6 okundu; tek seq'ler stride ile atlandı; seq 2 ok, 4 'ok', 6 ok; 3 'bad' tek -> stride atlaması
    assert st["source_frames_read"] == 6 and st["stride_skips"] == 3
    assert [p.seq for p in got] == [2, 4, 6] and st["frames_decoded"] == 3 and st["decode_failures"] == 0
    assert r.end_reason == "read_failed" and cap.released.is_set()
    assert all(p.camera_id == "cam1" and p.session_id == "run-1" and p.instance_id == "abc" for p in got)
    assert all(p.meta()["clock"] == "host_monotonic_read" for p in got)
    reads = [p.read_mono for p in got]
    assert reads == sorted(reads)                              # monotonic okuma zamanları


def test_reader_decode_failures_counted_and_bounded():
    cap = ListCap(["bad"] * 5 + ["ok"] * 3)
    r = fs.LiveFrameReader(cap, stride=1, capacity=10, max_age_sec=60, max_decode_failures=3).start()
    got = list(r.frames())
    r.close()
    assert got == [] and r.end_reason == "decode_failed" and r.stats()["decode_failures"] == 3


def test_reader_never_blocks_on_slow_consumer_and_keeps_newest():
    cap = ListCap(["ok"] * 200)
    r = fs.LiveFrameReader(cap, stride=1, capacity=2, max_age_sec=60).start()
    r._thread.join(5)                                          # tüketici hiç okumadı: okuyucu yine de bitti
    assert not r._thread.is_alive()
    st = r.stats()
    assert st["source_frames_read"] == 200 and st["queue_overflow"] == 198 and st["queue_depth"] == 2
    assert [p.seq for p in r.frames()] == [199, 200]


# ---------------------------------------------------------------- telemetri muhasebesi + bayraklar
def _tel(**kw):
    return telemetry.CameraTelemetry("cam1", sample_resources=False, **kw)


def _fresh_run(tel, cap_items, capacity=2, consume=None, run_id="r1"):
    tel.run_started(run_id, loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=1)
    cfg = fs.policy_config({"LIVE_FRAME_POLICY": "fresh", "LIVE_QUEUE_CAPACITY": str(capacity)})
    tel.set_frame_policy("fresh", "fresh", "live_source", cfg)
    r = fs.LiveFrameReader(ListCap(cap_items), capacity=capacity, max_age_sec=cfg["max_age_sec"]).start()
    tel.attach_reader(r)
    r._thread.join(5)
    n = 0
    for p in r.frames():
        if consume is not None and n >= consume:
            break
        tel.fresh_result(read_mono=p.read_mono, deq_mono=p.deq_mono, done_mono=time.perf_counter())
        tel.frame(t=n * 0.04, frame=None, persons=[], statuses={}, stage_ms={}, lag_sec=0.01)
        n += 1
    r.close()
    return r


def test_accounting_balances_and_accumulates_across_runs_of_same_instance():
    tel = _tel()
    _fresh_run(tel, ["ok"] * 50, consume=None)
    snap1 = tel.snapshot(resources=False)["perf"]["accounting"]   # okuyucu hâlâ bağlı: canlı sayaçlar
    tel.detach_reader()
    _fresh_run(tel, ["ok"] * 30, run_id="r2")                      # yeniden bağlanma: aynı süreç örneği
    tel.detach_reader()
    a = tel.snapshot(resources=False)["perf"]["accounting"]
    assert snap1["frames_retrieved"] == 50 and snap1["basis"] == "fresh_reader_counted"
    assert a["frames_retrieved"] == 80 and a["source_frames_observed"] == 80
    assert a["frames_retrieved"] == a["submitted_to_inference"] + a["queue_overflow_drops"] + a["stale_drops"]
    assert a["processed_ok"] == a["submitted_to_inference"] == 4  # her run'da kuyrukta kalan 2 kare işlendi
    assert a["upstream_drops"] is None and a["upstream_drops_basis"] == "not_observable_ffmpeg_socket_camera"
    other = _tel()                                                 # yeniden başlatma = yeni örnek: sıfırdan
    assert other.instance_id != tel.instance_id
    assert other.snapshot(resources=False)["perf"]["accounting"]["processed_ok"] == 0


def test_fifo_live_accounting_is_not_observable_not_zero():
    tel = _tel()
    tel.run_started("r", loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=2)
    tel.set_frame_policy("fifo", "fifo", "configured_fifo")
    tel.frame(t=0.08, frame=None, persons=[], statuses={}, stage_ms={})
    p = tel.snapshot(resources=False)["perf"]
    a, f = p["accounting"], p["freshness"]
    assert a["queue_overflow_drops"] is None and a["stale_drops"] is None and a["upstream_drops"] is None
    assert a["basis"] == "ultralytics_loader_not_observable" and p["frames"]["dropped_load"] is None
    assert f["effective"] == "fifo" and f["age_at_result_sec"] is None and p["lag_sec"]["basis"] == "nominal_fps_assumed"
    c = tel.compact()
    assert c["frame_policy"] == "fifo" and c["frame_age_sec"] is None and c["drop_ratio"] is None
    tf = _tel()
    tf.run_started("r", loop=1, source_kind="file", fps=25, width=4, height=4, vid_stride=1)
    pf = tf.snapshot(resources=False)["perf"]
    assert pf["accounting"]["queue_overflow_drops"] == 0 and pf["accounting"]["basis"] == "file_loader_sync"
    assert tf.compact()["frame_policy"] == "file"


def test_drop_flag_raised_under_overload_and_absent_when_keeping_up(monkeypatch):
    clk = Clock(0.0)
    tel = _tel(clock=clk)
    tel.run_started("r", loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=1)
    tel.set_frame_policy("fresh", "fresh", "live_source", fs.policy_config({"LIVE_FRAME_POLICY": "fresh"}))
    stats = {"frames_decoded": 0, "queue_overflow": 0, "stale": 0}
    tel.attach_reader(SimpleNamespace(stats=lambda: dict(stats, backpressure_sec=0.0, backpressure_active=False,
                                                         queue_depth=0)))
    for i in range(50):                                        # 5 sn: her karede 1 çözülür, düşme yok
        clk.t = i * 0.1
        stats["frames_decoded"] += 1
        tel.fresh_result(read_mono=i * 0.1, deq_mono=i * 0.1, done_mono=i * 0.1 + 0.05)
    s = tel.snapshot(resources=False)
    assert "frames_dropped" not in s["flags"] and "stale_frames" not in s["flags"]
    assert s["perf"]["freshness"]["window"]["ratio"] == 0.0
    for i in range(50, 100):                                   # sonraki 5 sn: her 3 kareden 2'si atıldı
        clk.t = i * 0.1
        stats["frames_decoded"] += 3
        stats["queue_overflow"] += 2
        tel.fresh_result(read_mono=i * 0.1, deq_mono=i * 0.1, done_mono=i * 0.1 + 0.05)
    s = tel.snapshot(resources=False)
    assert "frames_dropped" in s["flags"] and s["perf"]["freshness"]["window"]["ratio"] > 0.4
    assert tel.compact()["drop_ratio"] > 0.4 and tel.compact()["frame_policy"] == "fresh"


def test_stale_flag_on_stale_drop_or_late_result():
    clk = Clock(0.0)
    tel = _tel(clock=clk)
    tel.run_started("r", loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=1)
    tel.set_frame_policy("fresh", "fresh", "live_source", fs.policy_config({"LIVE_FRAME_POLICY": "fresh"}))
    stats = {"frames_decoded": 10, "queue_overflow": 0, "stale": 0}
    tel.attach_reader(SimpleNamespace(stats=lambda: dict(stats)))
    tel.fresh_result(read_mono=0.0, deq_mono=0.0, done_mono=0.1)
    clk.t = 1.0
    assert "stale_frames" not in tel.snapshot(resources=False)["flags"]
    stats["stale"] = 1
    clk.t = 2.0
    assert "stale_frames" in tel.snapshot(resources=False)["flags"]      # pencerede bayat düşme
    tel2 = _tel(clock=Clock(0.0))
    tel2.run_started("r", loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=1)
    tel2.set_frame_policy("fresh", "fresh", "live_source", fs.policy_config({"LIVE_FRAME_POLICY": "fresh"}))
    age = tel2.fresh_result(read_mono=0.0, deq_mono=0.2, done_mono=1.6)  # çıkarım uzun sürdü: sonuç 1.6 sn eski
    s = tel2.snapshot(resources=False)
    assert age == pytest.approx(1.6) and "stale_frames" in s["flags"] and s["perf"]["freshness"]["late_results"] == 1


def test_discontinuity_counted_by_host_read_gap():
    tel = _tel()
    tel.run_started("r", loop=1, source_kind="rtsp", fps=25, width=4, height=4, vid_stride=1)
    tel.set_frame_policy("fresh", "fresh", "live_source", fs.policy_config({"LIVE_FRAME_POLICY": "fresh"}))
    for r in (0.0, 0.04, 0.08, 2.5, 2.54):
        tel.fresh_result(read_mono=r, deq_mono=r, done_mono=r + 0.02)
    f = tel.snapshot(resources=False)["perf"]["freshness"]
    assert f["discontinuities"] == 1 and f["max_gap_sec"] == pytest.approx(2.42)
    tel.set_frame_policy("fresh", "fresh", "live_source", fs.policy_config({"LIVE_FRAME_POLICY": "fresh"}))
    tel.fresh_result(read_mono=100.0, deq_mono=100.0, done_mono=100.01)   # yeni run: run'lar arası boşluk sayılmaz
    assert tel.snapshot(resources=False)["perf"]["freshness"]["discontinuities"] == 1


def test_freshness_block_is_secret_free_and_json_safe():
    tel = _tel()
    _fresh_run(tel, ["ok"] * 10)
    blob = json.dumps(tel.snapshot(resources=False))
    for bad in ("rtsp://", "S3cr3t", "token", "snapshot_b64"):
        assert bad not in blob
    assert "host_monotonic_read" in blob


# ---------------------------------------------------------------- run_once 'fresh' (sahte YOLO, gerçek karar)
W, H, FPS = 640, 480, 25.0
PERSON, HELMET, VEST = (100, 100, 200, 400), (130, 90, 170, 130), (120, 200, 180, 300)


class _T:
    def __init__(self, a):
        self.a = np.asarray(a)

    def cpu(self):
        return self

    def numpy(self):
        return self.a


class _Boxes:
    def __init__(self, rows):
        self.cls = _T([r[0] for r in rows])
        self.xyxy = _T(np.array([r[1] for r in rows], dtype=float).reshape(-1, 4))
        self.conf = _T([r[2] for r in rows])
        self.id = _T([r[3] for r in rows])

    def __len__(self):
        return len(self.cls.a)


def frame_img(i):
    img = np.full((H, W, 3), 20 + (i * 37) % 200, np.uint8)
    img[:, 320:] = (((np.arange(W - 320) + i) % 20) < 10)[None, :, None] * 255   # doku: 'sinyal yok' sayılmasın
    img[0, 0, 0], img[0, 0, 1] = i // 256, i % 256
    return img


def frame_idx(img):
    return int(img[0, 0, 0]) * 256 + int(img[0, 0, 1])


class FreshCap:
    """Canlı kaynak: hem açılıştaki özellik yoklamasına (get) hem okuyucuya (grab/retrieve) hizmet eder."""
    instances = []

    def __init__(self, src, n=100, period=1 / FPS):
        self.n, self.period, self.i = n, period, 0
        self.next = time.perf_counter()
        FreshCap.instances.append(self)

    def get(self, prop):
        return {cv2.CAP_PROP_FPS: FPS, cv2.CAP_PROP_FRAME_WIDTH: W, cv2.CAP_PROP_FRAME_HEIGHT: H}.get(prop, 0)

    def isOpened(self):
        return True

    def grab(self):
        self.next += self.period
        dl = self.next - time.perf_counter()
        if dl > 0:
            time.sleep(dl)
        if self.i >= self.n:
            return False
        self.i += 1
        return True

    def retrieve(self):
        return True, frame_img(self.i)

    def release(self):
        pass


class FreshModel:
    """model.track(source=ndarray, persist=True): kare içeriğinden (sıra no) satırları bulur; 'infer_sec' kadar sürer."""
    names = {0: "helmet", 2: "vest", 6: "Person"}

    def __init__(self, rows_for, infer_sec=0.0):
        self.rows_for, self.infer_sec = rows_for, infer_sec
        self.predictor, self.calls, self.seen, self.kwargs = "eski", 0, [], []

    def track(self, **kw):
        assert "stream" not in kw and isinstance(kw["source"], np.ndarray) and kw["persist"] is True
        self.kwargs.append({k: v for k, v in kw.items() if k != "source"})
        if self.infer_sec:
            time.sleep(self.infer_sec)
        i = frame_idx(kw["source"])
        self.seen.append(i)
        self.calls += 1
        rows = self.rows_for(i)
        return [SimpleNamespace(orig_img=kw["source"], boxes=_Boxes(rows) if rows else None,
                                speed={"preprocess": 1.0, "inference": self.infer_sec * 1e3, "postprocess": 1.0})]


class RecSender:
    def __init__(self):
        self.frames, self.events, self.reports, self.event_frame = [], [], [], []

    def submit(self, jpg, payload, events=()):
        self.frames.append(payload)
        for e in events:
            self.events.append(e)
            self.event_frame.append(len(self.frames) - 1)

    def submit_report(self, body):
        self.reports.append(body)


def no_helmet(_i):
    return [(core.CLASS_PERSON, PERSON, 0.9, 1), (core.CLASS_VEST, VEST, 0.9, 951)]


@pytest.fixture
def fresh_env(monkeypatch):
    FreshCap.instances = []
    monkeypatch.setattr(d.cv2, "VideoCapture", FreshCap)
    monkeypatch.setattr(d, "VID_STRIDE", 1)
    monkeypatch.setattr(d, "LIVE_CFG", fs.policy_config({"LIVE_FRAME_POLICY": "fresh", "LIVE_QUEUE_CAPACITY": "2",
                                                          "LIVE_MAX_FRAME_AGE_SEC": "1.0"}))


def _run(model, src="rtsp://10.0.0.5/s", cid="camF"):
    s = RecSender()
    telemetry._REGISTRY.pop(cid, None)
    d.run_once(model, cid, "Giriş", src, s, 1)
    return s, telemetry.for_camera(cid)


def test_run_once_fresh_under_overload_keeps_frames_fresh_and_accounts(fresh_env):
    model = FreshModel(no_helmet, infer_sec=0.06)              # 25 fps kaynak, ~16 fps kapasite
    s, tel = _run(model)
    rep = s.reports[0]
    assert rep["run_status"] == "disconnected" and rep["end_reason"] == "source_lost"
    assert model.calls == len(s.frames) and model.calls < 100
    seen = model.seen
    assert seen == sorted(seen) and len(set(seen)) == len(seen)    # sıra korunur, tekrar yok
    snap = tel.snapshot(resources=False)["perf"]
    a, f = snap["accounting"], snap["freshness"]
    assert a["frames_retrieved"] == 100 and a["processed_ok"] == model.calls
    assert a["frames_retrieved"] == a["submitted_to_inference"] + a["queue_overflow_drops"] + a["stale_drops"]
    assert a["queue_overflow_drops"] > 0 and f["effective"] == "fresh"
    assert f["age_at_result_sec"]["max"] < 0.5                 # sınırlı: ~kuyruk + bir çıkarım
    assert snap["lag_sec"]["basis"] == "host_frame_age" and snap["queue"]["mode"] == "fresh_bounded"


def test_run_once_fresh_t_follows_host_time_not_frame_count(fresh_env):
    model = FreshModel(no_helmet, infer_sec=0.08)
    t0 = time.perf_counter()
    s, _ = _run(model)
    el = time.perf_counter() - t0
    last_t = s.frames[-1]["summary"]["t"]
    count_t = len(s.frames) / FPS                               # eski formül: işlenen kare sayısı / fps
    assert abs(last_t - el) < 0.6 and last_t > count_t * 1.5   # karar saati gerçek zamanı izler


def test_run_once_fresh_event_occurred_at_is_observation_time_and_snapshot_matches(fresh_env):
    model = FreshModel(no_helmet, infer_sec=0.03)
    s, _ = _run(model)
    starts = [(e, k) for e, k in zip(s.events, s.event_frame) if e["type"] == "start"]
    assert starts, "ihlal başlangıcı üretilmeli"
    e, k = starts[0]
    proc = model.seen[k]                                       # olay bu karede üretildi
    crop = cv2.imdecode(np.frombuffer(base64.b64decode(e["snapshot_b64"]), np.uint8), cv2.IMREAD_COLOR)
    assert abs(float(crop[5:, 5:].mean()) - (20 + (proc * 37) % 200)) < 3     # snapshot karar karesinden
    occ = protocol.datetime.fromisoformat(e["occurred_at"].replace("Z", "+00:00")).timestamp()
    assert occ <= time.time() and time.time() - occ < 10
    assert e["t"] == round(e["t"], 1)                          # dashboard 'tenth' kuralı


def test_run_once_fresh_not_used_for_file_even_if_configured(fresh_env, tmp_path):
    f = tmp_path / "v.mp4"
    f.write_bytes(b"x")

    class StreamModel:
        names = {}
        predictor = None

        def __init__(self):
            self.kw = None

        def track(self, **kw):
            self.kw = kw
            return iter(())
    m = StreamModel()
    s, tel = _run(m, src=str(f), cid="camFile")
    assert m.kw["stream"] is True and m.kw["vid_stride"] == 1 and "stream_buffer" not in m.kw
    fr = tel.snapshot(resources=False)["perf"]["freshness"]
    assert fr["requested"] == "fresh" and fr["effective"] == "fifo" and fr["reason"] == "file_source_keeps_all_frames"


def test_run_once_fifo_default_path_unchanged(monkeypatch):
    FreshCap.instances = []
    monkeypatch.setattr(d.cv2, "VideoCapture", FreshCap)
    monkeypatch.setattr(d, "VID_STRIDE", 1)

    class StreamModel:
        names = {}
        predictor = None
        kw = None

        def track(self, **kw):
            StreamModel.kw = kw
            return iter(())
    s, tel = _run(StreamModel(), cid="camFifo")
    assert StreamModel.kw["stream"] is True and StreamModel.kw["stream_buffer"] is True   # BUFFER=1 varsayılanı
    assert tel.snapshot(resources=False)["perf"]["queue"]["mode"] == "stream_buffer"
    assert len(FreshCap.instances) == 1                        # yalnız özellik yoklaması; okuyucu açılmadı


def test_occurred_at_default_is_processing_time():
    tr = protocol.IncidentTracker()
    ev = {"type": "start", "pid": 1, "t": 1.0, "missing": "Baretsiz", "helmet_rate": 0, "vest_rate": 100,
          "box": [1, 2, 3, 4]}
    before = time.time()
    e = protocol.enrich_event(ev, run_id="r", camera_id="c", tracker=tr)
    occ = protocol.datetime.fromisoformat(e["occurred_at"].replace("Z", "+00:00")).timestamp()
    assert before - 0.01 <= occ <= time.time() + 0.01
    e2 = protocol.enrich_event(dict(ev, type="ongoing"), run_id="r", camera_id="c", tracker=tr,
                               observed_at=1_700_000_000.25)
    assert e2["occurred_at"] == "2023-11-14T22:13:20.250Z"


# ---------------------------------------------------------------- PPE karar güvenliği (gerçek PPEMonitor)
def _feed(times, helmet_at):
    m = core.PPEMonitor()
    out = []
    for t in times:
        persons = [(1, PERSON, 0.9)]
        hm = {1: HELMET} if helmet_at(t) else {}
        st, ev = m.update(t, (W, H), persons, hm, {1: VEST})
        out.append((t, st[1][0], [e["type"] for e in ev]))
    return out


def test_old_evidence_expires_in_real_time_with_host_time_base():
    """Kişi önce baretli (6 sn), sonra baretsiz. Kare atılan akışta (ör. 5 kare/sn işlenen) karar saati gerçek
    zamanı izlediği için baret kanıtı WINDOW_SEC (gerçek) sonra pencereden düşer ve ihlal gerçek zamanda başlar.
    Kare-sayısı saatiyle (idx/25) aynı işlenen kareler 5 kat yavaş 'zaman' üretir: eski baret kanıtı ~5x daha uzun
    pencerede kalır ve ihlal geç (gerçek ~20 sn) görünür."""
    real = [i * 0.2 for i in range(1, 200)]                    # 5 kare/sn işlenen, 25 fps kaynak
    host = _feed(real, lambda t: t < 6.0)
    start_host = next(t for t, _s, ev in host if "start" in ev)
    framecount = _feed([i / 25 for i in range(1, 200)], lambda t: t < 6.0 / 5)   # aynı kareler, sayaç saati
    start_fc_idx = next(i for i, (_t, _s, ev) in enumerate(framecount) if "start" in ev)
    start_fc_real = real[start_fc_idx]
    assert 6.0 < start_host <= 6.0 + core.WINDOW_SEC + 0.5
    assert start_fc_real > start_host + 10                     # sayaç saati gerçek zamanda çok geç kalırdı


def test_gap_longer_than_window_needs_fresh_evidence_no_event_from_old_frames():
    """Uzun kesinti (ör. 6 sn kare yok) sonrası eski gözlemler pencereden düşer; yeni MIN_OBS gözlem toplanmadan
    olay (start/end) üretilmez. Kesintiden önce ihlal yoktu ve kesinti sonrası tek karelik baretsizlik ihlal
    üretmez."""
    times = [i * 0.1 for i in range(1, 60)] + [12.0 + i * 0.1 for i in range(0, 5)]
    res = _feed(times, lambda t: t < 6.0)
    assert all(not ev for _t, _s, ev in res)                   # 5 kare yetersiz: karar değişmez, olay yok


def test_flicker_not_amplified_by_drops_min_obs_enforced():
    """Atlanan kareler değerlendirilmiş sayılmaz: 4 sn pencerede MIN_OBS'tan az gözlem varsa karar verilmez."""
    times = [i * 0.6 for i in range(1, 7)]                     # 3.6 sn'de 6 gözlem (< MIN_OBS=8)
    res = _feed(times, lambda t: False)
    assert all(st == "ANALIZ" and not ev for _t, st, ev in res)


# ---------------------------------------------------------------- GERÇEK ByteTrack: kare atlama / kesinti
class _Dets:
    def __init__(self, xywh, conf, cls):
        self.xywh, self.conf, self.cls = np.asarray(xywh, float).reshape(-1, 4), np.asarray(conf, float), \
            np.asarray(cls, float)
        self.xyxy = np.c_[self.xywh[:, :2] - self.xywh[:, 2:] / 2, self.xywh[:, :2] + self.xywh[:, 2:] / 2]

    def __len__(self):
        return len(self.conf)

    def __getitem__(self, m):
        return _Dets(self.xywh[m], self.conf[m], self.cls[m])


def _bytetrack():
    from ultralytics.trackers.byte_tracker import BYTETracker
    from ultralytics.utils import YAML
    from ultralytics.utils.checks import check_yaml
    cfg = SimpleNamespace(**YAML.load(check_yaml(d.TRACKER)))
    return BYTETracker(args=cfg)


def _ids(trk, frames):
    out = []
    for x in frames:
        r = trk.update(_Dets([[x, 250, 100, 300]], [0.9], [6]))
        out.append(int(r[0][4]) if len(r) else None)
    return out


def test_bytetrack_keeps_id_when_frames_are_skipped_at_walking_speed():
    """Yürüme hızı ~25 px/kare (1080p'de ~1 m/sn kabaca). Her kare (FIFO) ve her 3. kare (yük düşmesi) aynı kimliği
    korur: kare atlama tek başına kimlik değiştirmez."""
    every = _ids(_bytetrack(), [200 + 4 * i for i in range(60)])
    third = _ids(_bytetrack(), [200 + 12 * i for i in range(20)])
    assert len({i for i in every[3:] if i is not None}) == 1
    assert len({i for i in third[3:] if i is not None}) == 1


def test_bytetrack_large_jump_after_gap_creates_new_id_documented_risk():
    """Uzun kesinti sonrası kişi kutusu artık örtüşmüyorsa ByteTrack YENİ kimlik verir (yeni pid -> PPEMonitor'de
    yeni kişi: ANALIZ'den başlar; aynı kişi için ikinci incident mümkün). Bu davranış FIFO'da da (örtme/occlusion)
    vardır; 'fresh' bunu hızlı harekette sıklaştırabilir — rapor §6 risk olarak yazılı, karar mantığı değişmedi."""
    trk = _bytetrack()
    a = _ids(trk, [200 + 4 * i for i in range(20)])
    b = _ids(trk, [900 + 4 * i for i in range(10)])            # 700 px sıçrama (kesinti)
    assert a[-1] is not None and b[-1] is not None and a[-1] != b[-1]
