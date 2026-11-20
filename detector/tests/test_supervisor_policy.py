"""FAZ 05 supervisor: saf karar mantığı (sahte saat) — üstel geri çekilme, devre kesici (yarı açık deneme), fatal
sınıflar, kararlı çalışma sonrası sıfırlama, çıkış kodu sınıflandırması ve varsayılan eşiklerin dedektör sabitleriyle
tutarlılığı. Süreç başlatılmaz; torch yüklenmez."""
import random

import pytest

import runstate as rs
from supervisor import Config, RestartPolicy, config_from_env


def _cfg(**kw):
    c = Config()
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def test_backoff_grows_exponentially_is_capped_and_jittered():
    p = RestartPolicy(_cfg(breaker_failures=100), random.Random(3))
    delays = [p.on_failure(float(i), "crash", 1.0, "exit_1").delay for i in range(10)]
    base = [min(300.0, 5.0 * 2 ** i) for i in range(10)]
    assert all(0.8 * b - 0.01 <= d <= 1.2 * b + 0.01 for b, d in zip(base, delays))
    assert base[:4] == [5, 10, 20, 40] and max(delays) <= 360.0


def test_resource_failure_waits_at_least_resource_minimum():
    p = RestartPolicy(_cfg(), random.Random(1))
    d = p.on_failure(0.0, "resource", 1.0, "out_of_memory")
    assert d.action == "restart" and d.delay >= 60.0


@pytest.mark.parametrize("reason", ["config_invalid", "model_unavailable", "outbox_unavailable", "instance_conflict"])
def test_fatal_is_never_restarted(reason):
    d = RestartPolicy(_cfg()).on_failure(0.0, "fatal", 1.0, reason)
    assert d.action == "fatal" and d.reason == reason and d.delay is None


def test_circuit_opens_after_burst_then_half_open_trial_then_fatal_storm():
    c = _cfg(breaker_failures=5, breaker_window_sec=900, breaker_cooldown_sec=1800, breaker_max_trips=3)
    p = RestartPolicy(c, random.Random(0))
    acts = [p.on_failure(float(t), "crash", 2.0, "exit_1").action for t in range(5)]
    assert acts == ["restart"] * 4 + ["open"]
    # cooldown sonrası tek deneme: o da kısa sürede çökerse devre HEMEN yeniden açılır (5 deneme beklenmez)
    assert p.on_failure(2000.0, "crash", 2.0, "exit_1").action == "open"
    assert p.on_failure(4000.0, "crash", 2.0, "exit_1").action == "open"
    d = p.on_failure(6000.0, "crash", 2.0, "exit_1")
    assert d.action == "fatal" and d.reason == "restart_storm"
    assert p.total_failures == 8                       # toplam 8 başlatma denemesi; sonsuz döngü yok


def test_failures_outside_window_do_not_trip_breaker():
    p = RestartPolicy(_cfg(breaker_failures=3, breaker_window_sec=100, stable_sec=10_000))
    acts = [p.on_failure(t, "crash", 1.0, "x").action for t in (0.0, 150.0, 300.0, 450.0)]
    assert acts == ["restart"] * 4


def test_stable_run_resets_counters_and_half_open_state():
    c = _cfg(breaker_failures=2, stable_sec=600)
    p = RestartPolicy(c, random.Random(0))
    p.on_failure(0.0, "crash", 1.0, "x")
    assert p.on_failure(1.0, "crash", 1.0, "x").action == "open" and p.half_open
    d = p.on_failure(5000.0, "crash", 700.0, "x")       # 700 sn sağlıklı çalıştıktan sonra çöktü
    assert d.action == "restart" and p.consecutive == 1 and not p.half_open and p.trips == 0
    assert d.delay <= 5.0 * 1.2 + 0.01                   # geri çekilme baştan


def test_hang_counts_as_restartable_failure():
    d = RestartPolicy(_cfg()).on_failure(0.0, "hang", 400.0, "hang:camA:hung")
    assert d.action == "restart"


@pytest.mark.parametrize("code,cls,reason", [
    (0, "ok", "exit_0"), (1, "crash", "exit_1"), (2, "fatal", "config_invalid"), (3, "fatal", "model_unavailable"),
    (4, "fatal", "outbox_unavailable"), (5, "fatal", "instance_conflict"), (6, "resource", "out_of_memory"),
    (7, "crash", "camera_worker_failed"), (0xC0000005, "crash", "nt_access_violation"),
    (0xC0000017, "resource", "nt_no_memory"), (0xC000012D, "resource", "nt_commitment_limit"),
    (-9, "crash", "signal_9"), (None, "crash", "unknown"), (42, "crash", "exit_42"),
])
def test_exit_classification(code, cls, reason):
    assert rs.classify_exit(code) == (cls, reason)


def test_aggregate_exit_priorities():
    assert rs.aggregate_exit({"a": 0, "b": 0}) == 0
    assert rs.aggregate_exit({"a": 1, "b": 0}) == rs.EXIT_WORKER_FAILED
    assert rs.aggregate_exit({"a": 3, "b": 1}) == rs.EXIT_MODEL
    assert rs.aggregate_exit({"a": 3, "b": 5, "c": 4}) == rs.EXIT_CONFLICT
    assert rs.aggregate_exit({"a": 6, "b": 0}) == rs.EXIT_RESOURCE
    assert rs.aggregate_exit({"a": 3}, failfast=rs.EXIT_WORKER_FAILED) == rs.EXIT_WORKER_FAILED


def test_model_error_code():
    assert rs.model_error_code("m.pt", FileNotFoundError("m.pt")) == rs.EXIT_MODEL
    assert rs.model_error_code("m.pt", RuntimeError("corrupt zip")) == rs.EXIT_MODEL
    assert rs.model_error_code("m.pt", MemoryError()) == rs.EXIT_RESOURCE
    assert rs.model_error_code("m.pt", RuntimeError("CUDA out of memory. Tried")) == rs.EXIT_RESOURCE


def test_default_thresholds_are_consistent_with_detector_timings():
    """Varsayılanların gerekçesi kodla bağlı: dedektörün kendi normal bekleme süreleri asla 'donma' sayılmamalı."""
    import outbox
    from pathlib import Path
    src = (Path(outbox.__file__).with_name("detector.py")).read_text(encoding="utf-8")
    import re

    def const(name, default):
        m = re.search(rf'{name} = \w+\(os\.getenv\("{name}", ([0-9.]+)\)\)', src)
        return float(m.group(1)) if m else default
    c = Config()
    read_timeout, reconnect_max = const("STREAM_READ_TIMEOUT_SEC", 10), const("RECONNECT_MAX_SEC", 60)
    drain, send = const("DRAIN_TIMEOUT", 10), const("SEND_TIMEOUT", 5)
    import telemetry
    assert c.hang_sec >= 2 * (read_timeout + reconnect_max)          # 300 >= 140: kopma/yeniden bağlanma donma değil
    assert c.health_stale_sec >= 10 * telemetry.HEALTH_EVERY         # 90 >= 50: 10+ sağlık yazımı kaçmalı
    assert c.manifest_stale_sec >= 30                                # ana döngü ~1 sn'de bir yazar
    assert c.graceful_timeout_sec >= drain + send + 5 + 10           # dedektörün kendi kapanış süresinden uzun
    assert c.backoff_base_sec >= 1 and c.backoff_max_sec <= 600
    assert c.stable_sec > c.startup_grace_sec
    assert c.breaker_cooldown_sec >= c.breaker_window_sec
    assert c.camera_down_critical_sec > reconnect_max


def test_config_from_env_parses_numbers_and_bools():
    env = {"SUPERVISOR_BACKOFF_BASE_SEC": "2.5", "SUPERVISOR_BREAKER_FAILURES": "7",
           "SUPERVISOR_RESTART_ON_HANG": "0", "SUPERVISOR_MIN_AVAILABLE_MB": " ", "UNRELATED": "x"}
    c = config_from_env(Config(), env)
    assert c.backoff_base_sec == 2.5 and c.breaker_failures == 7 and c.restart_on_hang is False
    assert c.min_available_mb == 2048.0                               # boş değer varsayılanı bozmaz


def test_restrict_dir_matches_outbox_rule(monkeypatch, tmp_path):
    """procutil.restrict_dir (supervisor, requests'siz) ile outbox.restrict_dir aynı komutları çalıştırır."""
    import outbox
    import procutil

    class R:
        returncode, stdout = 0, '"PC\\user","S-1-5-21-1-2-3-1001"'
    seen = {}
    for name, mod in (("outbox", outbox), ("procutil", procutil)):
        calls = seen[name] = []
        monkeypatch.setattr(mod.subprocess, "run", lambda argv, _c=calls, **kw: _c.append(argv) or R())
        monkeypatch.setattr(mod.os, "chmod", lambda p, m, _c=calls: _c.append(["chmod", m]))
        assert mod.restrict_dir(tmp_path) is True
    assert seen["outbox"] == seen["procutil"] and seen["outbox"]
