"""FAZ 05-B.1 makine düzeyi kamera kilidi: kamera kimliği OUTBOX_DIR'den bağımsız, kimlik bilgisi anahtara/dosyaya
girmez, OS kilidi (PID/dosya varlığı karar için kullanılmaz), çökmede OS bırakır, eşzamanlı başlatmada tek kazanan,
bayat dosya ve PID yeniden kullanımı yanıltmaz, başkasının kilidi silinmez, farklı kameralar engellenmez."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import camlock as cl
import runstate as rs

DET = Path(__file__).resolve().parents[1]
DASH = "http://localhost:8000"
PW, TOKEN, USER = "S3cr3tKamPw", "tok-05B-canary-77", "admincanary"
SRC = f"rtsp://{USER}:{PW}@10.0.0.7/stream1"


# ---------------------------------------------------------------- kimlik normalizasyonu
@pytest.mark.parametrize("a,b", [
    (SRC, "rtsp://viewer:baska@10.0.0.7:554/stream1/"),                     # farklı kimlik bilgisi, açık varsayılan port
    ("RTSP://CAM.local/x", "rtsp://cam.local:554/x"),
    (f"http://cam.local/video?token={TOKEN}&ch=1", "http://cam.local:80/video?ch=1&token=baska"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ"),
    ("rtsp://localhost:8554/a", "rtsp://127.0.0.1:8554/a"),
])
def test_same_physical_source_gives_same_identity(a, b):
    assert cl.source_identity(a) == cl.source_identity(b) is not None


@pytest.mark.parametrize("a,b", [
    ("rtsp://10.0.0.7/stream1", "rtsp://10.0.0.8/stream1"),                  # başka kamera
    ("rtsp://10.0.0.7/stream1", "rtsp://10.0.0.7/stream2"),                  # alt akış: ayrı kaynak sayılır
    ("rtsp://10.0.0.7:554/s", "rtsp://10.0.0.7:8554/s"),
    ("0", "1"),
    ("http://cam/v?ch=1", "http://cam/v?ch=2"),
])
def test_different_sources_give_different_identity(a, b):
    assert cl.source_identity(a) != cl.source_identity(b)


def test_identity_never_contains_credentials_and_files_are_not_cameras():
    for s in (SRC, f"http://{USER}:{PW}@cam/v?token={TOKEN}&apikey={TOKEN}"):
        ident = cl.source_identity(s)
        assert PW not in ident and USER not in ident and TOKEN not in ident
    assert cl.source_identity("videos/a.mp4") is None and cl.source_identity(r"C:\v\a.mp4") is None
    assert cl.source_identity("0") == "webcam:0"


def test_dashboard_identity_and_keys():
    assert cl.dashboard_identity("http://localhost:8000/") == cl.dashboard_identity("http://127.0.0.1:8000")
    assert cl.dashboard_identity("http://u:p@localhost:8000") == cl.dashboard_identity("http://localhost:8000")
    assert cl.dashboard_identity("http://localhost:8000") != cl.dashboard_identity("http://localhost:8001")
    k1 = dict(cl.keys("camA", SRC, DASH))
    assert set(k1) == {"camera_id", "source"}
    assert dict(cl.keys("camB", SRC, DASH))["source"] == k1["source"]       # kaynak anahtarı kimlikten bağımsız
    assert dict(cl.keys("camA", "rtsp://10.0.0.99/x", DASH))["camera_id"] == k1["camera_id"]
    assert dict(cl.keys("camA", SRC, "http://other:8000"))["camera_id"] != k1["camera_id"]
    assert [k for k, _ in cl.keys("camA", "videos/a.mp4", DASH)] == ["camera_id"]


def test_duplicate_sources_in_one_config():
    entries = [("a", "A", SRC), ("b", "B", "rtsp://x:y@10.0.0.7:554/stream1"), ("c", "C", "videos/a.mp4"),
               ("d", "D", "videos/a.mp4"), ("e", "E", "rtsp://10.0.0.8/s")]
    assert cl.duplicate_sources(entries) == [("a", "b")]                      # dosyalar fiziksel kamera değildir


def test_default_lock_dir_is_independent_of_outbox_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("PPE_CAMERA_LOCK_DIR", raising=False)
    monkeypatch.setenv("OUTBOX_DIR", str(tmp_path / "ob1"))
    d1 = cl.lock_dir()
    monkeypatch.setenv("OUTBOX_DIR", str(tmp_path / "ob2"))
    assert cl.lock_dir() == d1 and "outbox" not in str(d1).lower()
    monkeypatch.setenv("PPE_CAMERA_LOCK_DIR", str(tmp_path / "x"))
    assert cl.lock_dir() == tmp_path / "x"


# ---------------------------------------------------------------- tek süreç içi davranış
def test_second_lock_on_same_camera_is_refused_other_cameras_are_not(tmp_path):
    a = cl.CameraLock("camA", SRC, DASH, base=tmp_path)
    assert a.try_acquire()
    b = cl.CameraLock("kapi", "rtsp://other:pw@10.0.0.7:554/stream1", DASH, base=tmp_path)    # aynı kamera, başka ad
    assert not b.try_acquire() and b.conflict == "source" and not b.held
    c = cl.CameraLock("camA", "videos/a.mp4", DASH, base=tmp_path)                       # aynı dashboard + kimlik
    assert not c.try_acquire() and c.conflict == "camera_id"
    other = cl.CameraLock("camB", "rtsp://10.0.0.8/stream1", DASH, base=tmp_path)        # meşru: farklı kamera
    assert other.try_acquire()
    other_dash = cl.CameraLock("camA", "videos/b.mp4", "http://test-stack:9000", base=tmp_path)
    assert other_dash.try_acquire()                                                      # başka dashboard, dosya
    a.release()
    assert b.try_acquire()
    for lk in (b, other, other_dash):
        lk.release()


def test_acquisition_is_all_or_nothing(tmp_path):
    holder = cl.CameraLock("camA", "rtsp://10.0.0.50/x", DASH, base=tmp_path)            # yalnız camera_id çakışır
    assert holder.try_acquire()
    want = cl.CameraLock("camA", SRC, DASH, base=tmp_path)
    assert not want.try_acquire() and want.conflict == "camera_id"
    free_src = cl.CameraLock("camZ", SRC, DASH, base=tmp_path)                           # kaynak anahtarı tutulmadı
    assert free_src.try_acquire()
    free_src.release()
    holder.release()


def test_lock_files_hold_no_secrets_and_are_never_deleted(tmp_path):
    lk = cl.CameraLock("camA", f"http://{USER}:{PW}@10.0.0.7/v?token={TOKEN}", DASH, base=tmp_path)
    assert lk.try_acquire()
    blob = " ".join(p.name for p in tmp_path.iterdir())
    blob += " ".join(p.read_text(encoding="utf-8", errors="replace") for p in tmp_path.glob("*.owner.json"))
    for secret in (PW, USER, TOKEN, "10.0.0.7"):
        assert secret not in blob
    own = json.loads(next(tmp_path.glob("*.owner.json")).read_text(encoding="utf-8"))
    assert own["pid"] == os.getpid() and own["camera_id"] == "camA"
    names = {p.name for p in tmp_path.glob("*.lock")}
    lk.release()
    assert {p.name for p in tmp_path.glob("*.lock")} == names                           # kilit dosyası silinmez
    assert not list(tmp_path.glob("*.owner.json"))                                       # kendi bilgi dosyası temizlendi


def test_stale_files_and_reused_pid_do_not_block(tmp_path):
    """Önceki (ölmüş) sahipten kalan kilit dosyası + YAŞAYAN başka bir sürecin PID'ini gösteren bilgi dosyası:
    karar yalnız OS kilidine bakar -> alınır; o yabancı sürece dokunulmaz."""
    foreign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        for kind, name in cl.keys("camA", SRC, DASH):
            (tmp_path / f"{name}.lock").write_bytes(b"")
            rs.write_json_atomic(tmp_path / f"{name}.owner.json", {"pid": foreign.pid, "camera_id": "eski"})
        lk = cl.CameraLock("camA", SRC, DASH, base=tmp_path)
        assert lk.try_acquire()
        assert json.loads(next(tmp_path.glob("*.owner.json")).read_text())["pid"] == os.getpid()
        lk.release()
        assert foreign.poll() is None
    finally:
        foreign.kill()
        foreign.wait(10)


def test_lock_dir_unavailable_fails_closed(tmp_path, monkeypatch):
    f = tmp_path / "dosya"
    f.write_text("x")
    monkeypatch.setenv("PPE_CAMERA_LOCK_DIR", str(f))
    with pytest.raises(SystemExit) as ex:
        cl.acquire_for_worker("camA", SRC, DASH, wait=0, log=lambda m: None)
    assert ex.value.code == rs.EXIT_LOCK
    assert rs.classify_exit(rs.EXIT_LOCK) == ("fatal", "camera_lock_unavailable")


def test_worker_helper_conflict_message_has_no_secret_and_disable_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("PPE_CAMERA_LOCK_DIR", str(tmp_path))
    held = cl.acquire_for_worker("camA", SRC, DASH, wait=0, log=lambda m: None)
    lines = []
    with pytest.raises(SystemExit) as ex:
        cl.acquire_for_worker("kapi", "rtsp://u2:p2@10.0.0.7/stream1", DASH, wait=0.3, log=lines.append)
    assert ex.value.code == rs.EXIT_CONFLICT and "aynı kamera kaynağı" in lines[0]
    assert f"PID {os.getpid()}" in lines[0]
    assert PW not in lines[0] and "p2" not in lines[0] and "10.0.0.7" not in lines[0]
    held.release()
    monkeypatch.setenv("DETECTOR_CAMERA_LOCK", "0")
    assert cl.acquire_for_worker("camA", SRC, DASH, wait=0) is None


# ---------------------------------------------------------------- süreçler arası (OS sahipliği)
def _holder(tmp_path, cid="camA", src=SRC, wait=0.0):
    env = dict(os.environ, PPE_CAMERA_LOCK_DIR=str(tmp_path))
    p = subprocess.Popen([sys.executable, str(DET / "camlock.py"), cid, src, DASH, str(wait)], cwd=DET, env=env,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    return p, p.stdout.readline().strip()


def test_other_process_holding_camera_with_different_outbox_blocks_until_it_dies(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTBOX_DIR", str(tmp_path / "ob-ikinci"))                       # farklı OUTBOX_DIR önemsiz
    p, first = _holder(tmp_path)
    try:
        assert first == "locked"
        lk = cl.CameraLock("kapi", "rtsp://x:y@10.0.0.7:554/stream1", DASH, base=tmp_path)
        assert not lk.acquire(wait=0.5) and lk.conflict == "source"
        p.kill()                                                                         # beklenmedik ölüm
        p.wait(10)
        t0 = time.monotonic()
        assert lk.acquire(wait=10.0), "OS kilidi bırakmadı"
        release_sec = time.monotonic() - t0
        lk.release()
        assert release_sec < 10.0
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(10)
        p.stdin.close()
        p.stdout.close()


def test_normal_exit_of_holder_releases(tmp_path):
    p, first = _holder(tmp_path)
    assert first == "locked"
    p.stdin.close()                                                                      # normal çıkış
    p.wait(10)
    p.stdout.close()
    lk = cl.CameraLock("camA", SRC, DASH, base=tmp_path)
    assert lk.acquire(wait=5.0)
    lk.release()


RACE = r"""
import sys, time, pathlib
sys.path.insert(0, sys.argv[1])
import camlock
go = pathlib.Path(sys.argv[2])
lk = camlock.CameraLock(sys.argv[3], sys.argv[4], sys.argv[5])
while not go.exists():
    time.sleep(0.001)
print("locked" if lk.try_acquire() else "busy:" + str(lk.conflict), flush=True)
sys.stdin.read()
"""


@pytest.mark.parametrize("rnd", range(4))
def test_concurrent_starts_of_same_camera_have_exactly_one_winner(tmp_path, rnd):
    go = tmp_path / "go"
    env = dict(os.environ, PPE_CAMERA_LOCK_DIR=str(tmp_path / "locks"))
    # aynı kamera, her süreç farklı kimlik/kimlik bilgisiyle (farklı OUTBOX_DIR'li dedektörleri temsil eder) + bir
    # farklı kamera (meşru, engellenmemeli)
    specs = [(f"cam{i}", f"rtsp://u{i}:p{i}@10.0.0.7:554/stream1") for i in range(7)] + \
            [("baska", "rtsp://10.0.0.8/stream1")]
    procs = [subprocess.Popen([sys.executable, "-c", RACE, str(DET), str(go), cid, src, DASH], env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for cid, src in specs]
    try:
        time.sleep(1.5)                                                                  # hepsi içe aktarmayı bitirsin
        go.write_text("x")
        results = [p.stdout.readline().strip() for p in procs]
    finally:
        for p in procs:
            p.stdin.close()
            p.wait(10)
            p.stdout.close()
    same = results[:7]
    assert same.count("locked") == 1, results
    assert all(r == "busy:source" for r in same if r != "locked")
    assert results[7] == "locked"
