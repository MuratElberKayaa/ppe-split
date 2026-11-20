"""FAZ 05 dedektör tarafı: ana döngü _watch() — doğrudan çalıştırmada eski davranış (biten kamera loglanır, diğerleri
sürer), supervisor modunda manifest (kalp atışı), durdurma isteği (Ctrl+C ile aynı yol) ve fail-fast; kamera süreci
çıkış kodları (model yok / bellek / outbox bozuk / ikinci örnek); dedektör tek örnek kilidi; telemetry PID'i.
Gerçek süreç, model veya GPU gerekmez (kamera süreçleri sahte nesnelerdir)."""
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import detector as d
import outbox as outbox_mod
import runstate as rs
import telemetry as tm
from tests.test_lifecycle import _Sender, _Stop


class FakeProc:
    """multiprocessing.Process yerine: die_at turunda `code` ile biter; durdurma isteğine uyar (honors) veya takılır."""

    def __init__(self, pid, stop, die_at=None, code=0, honors=True):
        self.pid, self.stop, self.die_at, self.code, self.honors = pid, stop, die_at, code, honors
        self.exitcode, self.terminated, self.joins = None, False, 0

    def tick(self, n):
        if self.exitcode is None and self.die_at is not None and n >= self.die_at:
            self.exitcode = self.code

    def is_alive(self):
        return self.exitcode is None

    def join(self, timeout=None):
        self.joins += 1
        if self.exitcode is None and self.honors and self.stop.is_set():
            self.exitcode = 0

    def terminate(self):
        self.terminated = True
        self.exitcode = -15


def _run(procs, stop, *, state=None, supervised=False, on_tick=None, max_ticks=40):
    n = {"t": 0}

    def sleep(_):
        n["t"] += 1
        if on_tick:
            on_tick(n["t"])
        for p in procs.values():
            p.tick(n["t"])
        if n["t"] > max_ticks:
            raise AssertionError("_watch bitmedi")
    return d._watch(procs, stop, state, supervised, sleep=sleep), n["t"]


@pytest.fixture
def sup_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setattr(d, "DRAIN_TIMEOUT", 0.01)
    monkeypatch.setattr(d, "SEND_TIMEOUT", 0.01)
    stop_file = tmp_path / "detector.stop"
    monkeypatch.setenv("PPE_STOP_FILE", str(stop_file))
    monkeypatch.setenv("PPE_SUPERVISOR_SESSION", "sess-test")
    writer = rs.RunStateWriter(tmp_path / "state.json", "sess-test", outbox_dir=tmp_path / "outbox")
    return writer, stop_file


# ---------------------------------------------------------------- doğrudan çalıştırma (eski davranış)
def test_unsupervised_worker_exit_does_not_stop_others(capsys):
    stop = threading.Event()
    procs = {"a": FakeProc(1, stop, die_at=2, code=1), "b": FakeProc(2, stop, die_at=6, code=0)}
    rc, ticks = _run(procs, stop)
    assert ticks >= 6 and not stop.is_set()                  # 'b' a'nın çökmesinden sonra çalışmaya devam etti
    out = capsys.readouterr().out
    assert "[a] süreç sona erdi (çıkış kodu 1)" in out      # son biten süreç döngü dışında kalır (eski davranış)
    assert rc == rs.EXIT_WORKER_FAILED                       # FAZ 05: çıkış kodu nedeni taşır (önceden hep 0)


def test_unsupervised_clean_end_and_ctrl_c():
    stop = threading.Event()
    rc, _ = _run({"a": FakeProc(1, stop, die_at=2, code=0)}, stop)
    assert rc == 0
    stop = threading.Event()

    def ki(n):
        if n == 2:
            raise KeyboardInterrupt
    rc, _ = _run({"a": FakeProc(1, stop)}, stop, on_tick=ki)
    assert rc == 0 and stop.is_set()                         # Ctrl+C: kontrollü kapanış, kullanıcı durdurması = 0


# ---------------------------------------------------------------- supervisor modu
def test_supervised_crash_fails_fast_and_writes_manifest(sup_env, capsys):
    writer, _ = sup_env
    stop = threading.Event()
    procs = {"camA": FakeProc(101, stop, die_at=2, code=1), "camB": FakeProc(102, stop)}
    rc, ticks = _run(procs, stop, state=writer, supervised=True)
    assert rc == rs.EXIT_WORKER_FAILED and stop.is_set() and ticks <= 3
    assert procs["camB"].exitcode == 0 and not procs["camB"].terminated   # diğer kamera kontrollü kapandı
    m = rs.read_json(writer.path)
    assert m["session"] == "sess-test" and m["phase"] == "exited" and m["seq"] >= 3
    assert m["workers"]["camA"] == {**m["workers"]["camA"], "pid": 101, "alive": False, "exitcode": 1}
    assert m["workers"]["camB"]["exitcode"] == 0
    assert m["workers"]["camA"]["health_file"].endswith("camA.health.json")
    assert Path(m["workers"]["camA"]["health_file"]).is_absolute()
    assert "kontrollü durdurulup dedektör yeniden başlatılacak" in capsys.readouterr().out


def test_supervised_memory_death_is_resource_class(sup_env):
    writer, _ = sup_env
    stop = threading.Event()
    rc, _ = _run({"a": FakeProc(1, stop, die_at=1, code=0xC0000017), "b": FakeProc(2, stop)}, stop, state=writer,
                 supervised=True)
    assert rc == rs.EXIT_RESOURCE


def test_supervised_fatal_worker_keeps_other_cameras_until_stop_request(sup_env):
    writer, stop_file = sup_env
    stop = threading.Event()
    seen = []

    def on_tick(n):
        if n == 3:
            seen.append(rs.read_json(writer.path))
        if n == 6:
            stop_file.write_text("x")
    procs = {"a": FakeProc(1, stop, die_at=1, code=rs.EXIT_OUTBOX), "b": FakeProc(2, stop)}
    rc, ticks = _run(procs, stop, state=writer, supervised=True, on_tick=on_tick)
    assert rc == 0 and ticks >= 6                             # fatal kamera fail-fast tetiklemedi; durdurma = 0
    assert seen[0]["phase"] == "running" and seen[0]["workers"]["a"]["exitcode"] == rs.EXIT_OUTBOX
    assert seen[0]["workers"]["b"]["alive"] is True


def test_all_workers_fatal_exits_with_fatal_code(sup_env):
    writer, _ = sup_env
    stop = threading.Event()
    procs = {"a": FakeProc(1, stop, die_at=1, code=rs.EXIT_MODEL), "b": FakeProc(2, stop, die_at=1, code=rs.EXIT_MODEL)}
    rc, _ = _run(procs, stop, state=writer, supervised=True)
    assert rc == rs.EXIT_MODEL


def test_stop_request_uses_graceful_path_and_terminates_stuck_worker(sup_env, capsys):
    writer, stop_file = sup_env
    stop = threading.Event()
    procs = {"a": FakeProc(1, stop), "b": FakeProc(2, stop, honors=False)}
    rc, _ = _run(procs, stop, state=writer, supervised=True, on_tick=lambda n: n == 2 and stop_file.write_text("x"))
    assert rc == 0 and stop.is_set()
    assert procs["a"].exitcode == 0 and procs["b"].terminated            # takılan kamera zorla sonlandırıldı
    out = capsys.readouterr().out
    assert "Durdurma isteği alındı" in out and "zorla sonlandırılıyor" in out


def test_without_supervisor_env_no_manifest_and_no_stop_file(tmp_path, monkeypatch):
    monkeypatch.delenv("PPE_STOP_FILE", raising=False)
    monkeypatch.delenv("PPE_RUN_STATE_FILE", raising=False)
    monkeypatch.delenv("PPE_SUPERVISOR_SESSION", raising=False)
    assert rs.RunStateWriter.from_env() is None and rs.stop_file() is None and not rs.supervised()
    assert rs.wait_for_job(0.01) is True


# ---------------------------------------------------------------- kamera süreci çıkış kodları
def _stream_worker(monkeypatch, *, yolo=None, sender="default"):
    monkeypatch.setattr(d.telemetry.CameraTelemetry, "set_output", lambda self, p: None)
    monkeypatch.setattr(d, "_make_sender", lambda cid, name: _Sender() if sender == "default" else sender)
    if yolo is not None:
        monkeypatch.setattr(d, "YOLO", yolo)
    with pytest.raises(SystemExit) as ex:
        d.stream_worker("camX", "Kule", "videos/a.mp4", 0, _Stop())
    return ex.value.code


def _raise(exc):
    def f(path):
        raise exc
    return f


def test_missing_model_exits_fatal(monkeypatch):
    assert _stream_worker(monkeypatch, yolo=_raise(FileNotFoundError("models/best.pt"))) == rs.EXIT_MODEL


def test_model_out_of_memory_exits_resource(monkeypatch):
    assert _stream_worker(monkeypatch, yolo=_raise(MemoryError())) == rs.EXIT_RESOURCE


def test_outbox_unavailable_exit_codes(monkeypatch):
    tm._REGISTRY.clear()
    d._SENDER_FAILURES.pop("camX", None)
    assert _stream_worker(monkeypatch, sender=None) == rs.EXIT_OUTBOX
    d._SENDER_FAILURES["camX"] = rs.EXIT_CONFLICT
    try:
        assert _stream_worker(monkeypatch, sender=None) == rs.EXIT_CONFLICT
    finally:
        d._SENDER_FAILURES.pop("camX", None)
        tm._REGISTRY.clear()


def test_make_sender_records_conflict_and_corruption(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTBOX_DIR", str(tmp_path))
    monkeypatch.setattr(d, "OUTBOX_ENABLED", True)
    held = outbox_mod.Outbox(outbox_mod.path_for("camL"), "camL", lock_timeout=0.1)
    try:
        assert d._make_sender("camL", "L") is None and d._SENDER_FAILURES["camL"] == rs.EXIT_CONFLICT
    finally:
        held.close()
    (tmp_path / "camC.sqlite3").write_bytes(b"bu bir sqlite dosyasi degil" * 100)
    assert d._make_sender("camC", "C") is None and d._SENDER_FAILURES["camC"] == rs.EXIT_OUTBOX
    assert (tmp_path / "camC.sqlite3").exists()               # bozuk dosya silinmedi


# ---------------------------------------------------------------- tek örnek kilidi
def test_instance_lock_refuses_second_detector_on_same_outbox(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTBOX_DIR", str(tmp_path / "ob"))
    calls = []
    monkeypatch.setattr(outbox_mod, "restrict_dir", lambda p: calls.append(p) or True)
    holder = subprocess.Popen([sys.executable, str(Path(rs.__file__)), str(tmp_path / "ob" / "detector.lock")],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        assert d._instance_lock() is None
    finally:
        holder.stdin.close()
        holder.wait(10)
    lk = d._instance_lock()
    assert isinstance(lk, rs.InstanceLock)
    lk.release()
    monkeypatch.setenv("DETECTOR_INSTANCE_LOCK", "0")
    assert d._instance_lock() is True


def test_instance_lock_restricts_newly_created_outbox_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTBOX_DIR", str(tmp_path / "yeni"))
    calls = []
    monkeypatch.setattr(outbox_mod, "restrict_dir", lambda p: calls.append(p) or True)
    lk = d._instance_lock()
    lk.release()
    assert calls == [tmp_path / "yeni"]


def test_main_refuses_second_instance_without_starting_workers(monkeypatch):
    monkeypatch.setattr(d, "parse_sources", lambda: [("camA", "A", "videos/a.mp4")])
    monkeypatch.setattr(d, "_instance_lock", lambda: None)
    monkeypatch.setattr(d.mp, "get_context", lambda *_: pytest.fail("kamera süreci başlatılmamalıydı"))
    assert d.main() == rs.EXIT_CONFLICT


def test_telemetry_snapshot_carries_own_pid():
    import os
    t = tm.CameraTelemetry("camP", sample_resources=False)
    assert t.snapshot(resources=False)["pid"] == os.getpid()
    assert "pid" not in t.compact()                           # dashboard'a giden özet değişmedi
