"""FAZ 07-A.1 ölçüm araçlarının kendisi: piksel damgası (çekim zamanı + sıra), kurulu Ultralytics LoadStreams'in
birebir alınması, kurtarma süresi hesabı, perfmon beyaz listesi (muhasebe/tazelik), perfbench 'fresh' denetimleri."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "detector"))
import freshbench as fb  # noqa: E402
import perfbench  # noqa: E402
import perfmon  # noqa: E402


def test_stamp_roundtrip_through_jpeg_and_rejects_black_or_garbage():
    img = np.full((360, 640, 3), 120, np.uint8)
    fb.stamp(img, 98_765_432_109_876, 123_456)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    assert fb.unstamp(cv2.imdecode(buf, cv2.IMREAD_COLOR)) == (98_765_432_109_876, 123_456)
    assert fb.unstamp(np.zeros((360, 640, 3), np.uint8)) is None          # Ultralytics'in siyah karesi
    assert fb.unstamp(np.full((360, 640, 3), 255, np.uint8)) is None      # denetim tutmaz
    assert fb.unstamp(None) is None and fb.unstamp(np.zeros((5, 5), np.uint8)) is None


def test_installed_loadstreams_is_extracted_verbatim_without_torch():
    cls, prov = fb.load_ultralytics_loadstreams()
    assert cls.__name__ == "LoadStreams" and callable(cls.update) and callable(cls.__next__)
    assert len(prov["loadstreams_sha256"]) == 64 and prov["ultralytics_version"]


def test_recovery_sec():
    tl = [[k, 50.0] for k in range(10)] + [[k, 5000.0] for k in range(10, 22)] + [[k, 60.0] for k in range(22, 40)]
    assert fb.recovery_sec(tl, 20, 500) == 2
    assert fb.recovery_sec([[k, 5000.0] for k in range(20, 40)], 20, 500) is None


def test_perfmon_whitelists_accounting_and_freshness_only():
    h = {"camera_id": "cam1", "pid": 1, "state": "connected",
         "perf": {"instance_id": "abcdef012345", "accounting": {"basis": "fresh_reader_counted", "frames_retrieved": 10,
                                                                "stale_drops": 1, "upstream_drops": None,
                                                                "source": "rtsp://u:p@h"},
                  "freshness": {"effective": "fresh", "current_age_sec": 0.1, "age_at_result_sec": {"p50": 0.1},
                                "window": {"ratio": 0.2}, "token": "x"}}}
    c = perfmon.camera_from_health(h, 0.5)
    assert c["accounting"]["frames_retrieved"] == 10 and c["accounting"]["upstream_drops"] is None
    assert c["freshness"]["drop_ratio_window"] == 0.2 and c["freshness"]["effective"] == "fresh"
    blob = json.dumps(c)
    assert "rtsp" not in blob and "token" not in blob


def _inst(retrieved=100, sub=40, ov=58, st=0, upstream=None, amax=0.2, flags=(), basis="host_frame_age"):
    return {"accounting_last": {"frames_retrieved": retrieved, "submitted_to_inference": sub,
                                "queue_overflow_drops": ov, "stale_drops": st, "upstream_drops": upstream},
            "freshness_last": {"age_at_result_sec": {"p99": amax, "max": amax}},
            "flags_seen": list(flags), "lag_sec": {"basis": basis}}


def test_perfbench_fresh_checks_pass_and_fail():
    a = SimpleNamespace(capacity=2, max_age=1.0, infer_ms=60.0, stride=1, fps=25.0, scenario="overload")
    ok = perfbench.fresh_checks("cam1", _inst(flags=("frames_dropped",)), a)
    assert all(c["ok"] for c in ok), ok
    bad = perfbench.fresh_checks("cam1", _inst(retrieved=200, upstream=0, amax=5.0, flags=()), a)
    failed = {c["check"] for c in bad if not c["ok"]}
    assert {"cam1_fresh_accounting_balanced", "cam1_fresh_upstream_drops_not_claimed", "cam1_fresh_age_bounded",
            "cam1_fresh_overload_flagged_not_healthy"} <= failed
    n = SimpleNamespace(capacity=2, max_age=1.0, infer_ms=20.0, stride=2, fps=25.0, scenario="steady")
    assert not all(c["ok"] for c in perfbench.fresh_checks("cam1", _inst(flags=("frames_dropped",)), n))
