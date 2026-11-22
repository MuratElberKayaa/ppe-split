"""FAZ 06-C: dashboard'da yönetilen kamera yapılandırmasının dedektör bilgisayarına uygulanması (camconfig.py) ve
dedektör açılışı (parse_sources + CAMERA_CONFIG_FILE). Sahte dashboard (yerel http.server) ile; gerçek dashboard,
gerçek kamera veya üretim .env kullanılmaz. Kimlik bilgisi dosyaya/çıktıya/rapora hiç yazılmamalı."""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import camconfig as cc
import camlock
import protocol

DET = Path(__file__).resolve().parents[1]
PW = "Gizli:P@ss/w0rd#1"                                     # özel karakterli parola (URL kodlaması sınanır)


def cam(cid="kapi1", **over):
    c = {"camera_id": cid, "name": "Giriş kapısı", "scheme": "rtsp", "host": "10.0.5.21", "port": 554,
         "path": "/stream1", "enabled": True, "credential_required": True, "config_version": 3}
    c.update(over)
    return c


def doc(*cams):
    return {"schema": cc.SCHEMA, "generated_at": "2026-11-22T00:00:00Z", "cameras": list(cams)}


ENV = {"CAMERA_CRED_kapi1": f"admin:{PW}", "CAMERA_CRED_depo": "viewer:abc"}


# ---------------------------------------------------------------- doğrulama ve adres
@pytest.mark.parametrize("over,code", [
    ({"camera_id": "bad id"}, "camera_id_invalid"), ({"name": "a=b"}, "name_invalid"), ({"name": "[x]"}, "name_invalid"),
    ({"scheme": "http"}, "scheme_invalid"), ({"host": "admin:pw@10.0.0.1"}, "host_invalid"),
    ({"host": "a b"}, "host_invalid"), ({"port": 0}, "port_invalid"), ({"port": True}, "port_invalid"),
    ({"path": "stream"}, "path_invalid"), ({"path": "/s@x"}, "path_invalid"),
    ({"path": "/s?token=abc"}, "path_has_secret"), ({"enabled": "yes"}, "enabled_invalid"),
    ({"config_version": 0}, "version_invalid"),
])
def test_invalid_camera_entries_are_rejected(over, code):
    with pytest.raises(cc.ConfigError) as e:
        cc.validate_doc(doc(cam(**over)))
    assert e.value.code == code


def test_schema_and_duplicates_rejected():
    with pytest.raises(cc.ConfigError, match="schema_invalid"):
        cc.validate_doc({"schema": "x", "cameras": []})
    with pytest.raises(cc.ConfigError, match="camera_id_duplicate"):
        cc.validate_doc(doc(cam(), cam()))


def test_sensitive_keys_match_protocol_and_dashboard():
    spec = importlib.util.spec_from_file_location("dash_camconf", DET.parent / "dashboard" / "camconf.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert cc.SENSITIVE_KEYS == protocol.SENSITIVE_KEYS == m.SENSITIVE_KEYS
    assert m.DEFAULT_PORTS == {k: camlock.DEFAULT_PORTS[k] for k in ("rtsp", "rtsps")}


def test_url_built_with_encoded_credentials_and_same_lock_identity():
    items, versions, errors = cc.entries_for(cc.validate_doc(doc(cam())), ENV)
    assert errors == {} and versions == {"kapi1": 3}
    cid, name, src = protocol.camera_entries(items)[0][0]
    assert (cid, name) == ("kapi1", "Giriş kapısı")
    assert src == "rtsp://admin:Gizli%3AP%40ss%2Fw0rd%231@10.0.5.21:554/stream1"
    # kilit kimliği kimlik bilgisinden bağımsız: aynı kamera elle .env'de yazılsa da aynı kaynak sayılır
    assert camlock.source_identity(src) == camlock.source_identity("rtsp://baska:parola@10.0.5.21/stream1/")
    assert PW not in protocol.redact_source(src)


def test_credential_rules():
    c = cc.validate_doc(doc(cam(), cam("depo", host="10.0.5.22", credential_required=False),
                            cam("kule", host="10.0.5.23"), cam("pasif", host="10.0.5.24", enabled=False)))
    items, versions, errors = cc.entries_for(c, {**ENV, "CAMERA_CRED_depo": ""})
    assert errors == {"kule": "credential_missing"} and set(versions) == {"kapi1", "depo"}
    assert any(i.endswith("=rtsp://10.0.5.22:554/stream1") for i in items)       # kimlik bilgisi istemeyen kamera
    with pytest.raises(cc.ConfigError, match="credential_invalid"):
        cc.credential("kapi1", {"CAMERA_CRED_kapi1": "parola-tek-parca"})
    assert cc.credential("kapi1", {}) is None


# ---------------------------------------------------------------- dosya ve dedektör açılışı
def test_load_sources_fail_closed(tmp_path):
    p = tmp_path / "cameras.json"
    with pytest.raises(cc.ConfigError, match="config_file_missing"):
        cc.load_sources(p, ENV)
    p.write_text("{yarım", encoding="utf-8")
    with pytest.raises(cc.ConfigError, match="config_file_corrupt"):
        cc.load_sources(p, ENV)
    p.write_text(json.dumps(doc(cam(), cam("kule", host="10.0.5.23"))), encoding="utf-8")
    with pytest.raises(cc.ConfigError) as e:                   # bir kamerada bile eksik -> hiç başlatma (kod 2)
        cc.load_sources(p, ENV)
    assert (e.value.code, e.value.camera_id) == ("credential_missing", "kule")


def test_parse_sources_merges_managed_with_legacy_and_publishes_versions(tmp_path, monkeypatch):
    import detector as d
    p = tmp_path / "cameras.json"
    p.write_text(json.dumps(doc(cam(), cam("pasif", host="10.0.5.24", enabled=False))), encoding="utf-8")
    monkeypatch.setattr(d.sys, "argv", ["detector.py"])
    monkeypatch.setenv("CAMERA_CONFIG_FILE", str(p))
    monkeypatch.setenv("CAMERA_CRED_kapi1", f"admin:{PW}")
    monkeypatch.setenv("VIDEO_SOURCES", "[kule]Kule=videos/kule.mp4")
    monkeypatch.delenv(cc.VERSIONS_ENV, raising=False)
    entries = d.parse_sources()
    assert [(c, n) for c, n, _ in entries] == [("kule", "Kule"), ("kapi1", "Giriş kapısı")]   # pasif kamera yok
    assert cc.version_for("kapi1") == 3 and cc.version_for("kule") is None
    monkeypatch.delenv("VIDEO_SOURCES")
    monkeypatch.setenv("CAMERA_CRED_kapi1", f"admin:{PW}")           # 06-D: açılışta ortamdan temizlenir
    assert [c for c, _, _ in d.parse_sources()] == ["kapi1"]          # videos/ yedeği KULLANILMAZ
    monkeypatch.setenv("CAMERA_CRED_kapi1", "")
    with pytest.raises(cc.ConfigError, match="credential_missing"):
        d.parse_sources()


def test_detector_main_exits_2_on_config_error(tmp_path, monkeypatch, capsys):
    import detector as d
    monkeypatch.setattr(d.sys, "argv", ["detector.py"])
    monkeypatch.setenv("CAMERA_CONFIG_FILE", str(tmp_path / "yok.json"))
    with pytest.raises(SystemExit) as e:
        d.main()
    assert e.value.code == 2 and "config_file_missing" in capsys.readouterr().out


def test_cli_args_still_override_config_file(tmp_path, monkeypatch):
    import detector as d
    monkeypatch.setattr(d.sys, "argv", ["detector.py", "[x]X=videos/x.mp4"])
    monkeypatch.setenv("CAMERA_CONFIG_FILE", str(tmp_path / "yok.json"))       # okunmaz
    assert [c for c, _, _ in d.parse_sources()] == ["x"]


def test_managed_and_legacy_same_physical_camera_is_detected_as_duplicate():
    items, _, _ = cc.entries_for(cc.validate_doc(doc(cam())), ENV)
    entries, _ = protocol.camera_entries(["[eski]Eski=rtsp://u:p@10.0.5.21:554/stream1/"] + items)
    assert camlock.duplicate_sources(entries) == [("eski", "kapi1")]          # main -> kod 2 (FAZ 05-B kuralı)


def test_run_once_frames_carry_config_version(monkeypatch):
    from tests import test_run_once as t
    import detector as d
    monkeypatch.setattr(d.cv2, "VideoCapture", t.FakeCap)
    monkeypatch.setattr(d, "VID_STRIDE", 1)
    cc.publish_versions({"cam1": 7})
    try:
        s, _ = t.run(frames=[t.person()] * 15)
    finally:
        cc.publish_versions({})
    assert s.frames and all(f["meta"]["config_version"] == 7 for f in s.frames)
    s, _ = t.run(frames=[t.person()] * 3)
    assert all("config_version" not in f["meta"] for f in s.frames)           # yönetilmeyen kamera: alan yok


# ---------------------------------------------------------------- sync (sahte dashboard)
class FakeDash:
    def __init__(self, cams, status=200):
        self.cams, self.status, self.reports, self.tokens = cams, status, [], []
        outer = self

        class H(BaseHTTPRequestHandler):
            def _send(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):                                        # noqa: N802
                outer.tokens.append(self.headers.get("X-Token"))
                self._send(outer.status, doc(*outer.cams) if outer.status == 200 else {"detail": "x"})

            def do_POST(self):                                       # noqa: N802
                outer.reports.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self._send(200, {"ok": True})

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def dash():
    made = []

    def make(*cams, status=200):
        made.append(FakeDash(list(cams), status))
        return made[-1]
    yield make
    for m in made:
        m.close()


def _sync(path, d, env=ENV, **kw):
    lines = []
    rc = cc.sync(path, env=env, out=lines.append, url=d.url, token="tok-test", **kw)
    return rc, "\n".join(lines)


def test_sync_writes_credential_free_file_reports_staged_and_keeps_backup(tmp_path, dash):
    p = tmp_path / "cameras.json"
    d = dash(cam(), cam("pasif", host="10.0.5.24", enabled=False, config_version=2))
    rc, out = _sync(p, d, env={**ENV, "CAMERA_CONFIG_FILE": str(p)})
    assert rc == 0 and d.tokens == ["tok-test"]
    raw = p.read_text(encoding="utf-8")
    for s in (PW, "admin", "Gizli", "%40"):
        assert s not in raw and s not in out and s not in json.dumps(d.reports)
    assert d.reports[-1]["cameras"] == {"kapi1": {"version": 3, "result": "staged", "reason": None},
                                         "pasif": {"version": 2, "result": "staged", "reason": None}}
    assert "yeniden başlatın" in out
    d.cams = [cam(config_version=4, path="/stream2")]
    assert _sync(p, d)[0] == 0
    assert json.loads((tmp_path / "cameras.json.bak").read_text(encoding="utf-8"))["cameras"][0]["config_version"] == 3
    assert cc.rollback(p) and cc.read_file(p)[0]["config_version"] == 3         # geri alma
    assert cc.rollback(p) and cc.read_file(p)[0]["config_version"] == 4         # geri almanın geri alınması


def test_sync_all_or_nothing_on_missing_credential(tmp_path, dash):
    p = tmp_path / "cameras.json"
    d = dash(cam())
    assert _sync(p, d)[0] == 0
    before = p.read_bytes()
    d.cams = [cam(config_version=4), cam("kule", host="10.0.5.23", config_version=1)]
    rc, out = _sync(p, d)
    assert rc == 1 and p.read_bytes() == before                                # çalışan yapılandırma değişmedi
    assert d.reports[-1]["cameras"] == {"kule": {"version": 1, "result": "failed", "reason": "credential_missing"}}
    assert "YAZILMADI" in out and "CAMERA_CRED_" in out


def test_sync_rejects_duplicate_physical_source(tmp_path, dash):
    d = dash(cam(), cam("depo", host="10.0.5.21", path="/stream1/", credential_required=False))
    rc, _ = _sync(tmp_path / "c.json", d)
    assert rc == 1 and d.reports[-1]["cameras"]["depo"]["reason"] == "duplicate_source"
    assert not (tmp_path / "c.json").exists()


@pytest.mark.parametrize("status,code", [(401, "dashboard_auth_failed"), (500, "dashboard_http_500")])
def test_sync_dashboard_errors_change_nothing(tmp_path, dash, status, code):
    p = tmp_path / "c.json"
    rc, out = _sync(p, dash(cam(), status=status))
    assert rc == 2 and code in out and not p.exists()


def test_sync_unreachable_and_dry_run(tmp_path, dash):
    lines = []
    assert cc.sync(tmp_path / "c.json", env=ENV, out=lines.append, url="http://127.0.0.1:9", token="t") == 2
    assert "dashboard_unreachable" in lines[0]
    d = dash(cam())
    rc, out = _sync(tmp_path / "c.json", d, dry_run=True)
    assert rc == 0 and not (tmp_path / "c.json").exists() and d.reports == [] and "Kuru çalıştırma" in out


def test_invalid_response_from_dashboard_is_rejected(tmp_path, dash):
    d = dash(cam(host="admin:pw@10.0.0.1"))
    rc, out = _sync(tmp_path / "c.json", d)
    assert rc == 2 and "host_invalid" in out and "pw" not in out and not (tmp_path / "c.json").exists()
