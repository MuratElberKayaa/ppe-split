"""FAZ 06-D güvenli kamera kimlik bilgisi: credstore (GERÇEK Windows Credential Manager, test ad alanında), CLI
(set/status/remove), .env geçişi (kuru çalıştırma, uygulama, kısmi hata geri alma, çakışma, tekrar), düz metin
temizliği, dedektör entegrasyonu (store modunda ana süreç parolalı adres tutmaz; kamera süreci fail-closed).
Yalnız SAHTE kimlik bilgileri; gerçek 'PPE-Detector/camera/*' kayıtlarına dokunulmaz (conftest ad alanı)."""
import json
import os
import sys
import threading
from pathlib import Path

import pytest

import camconfig as cc
import credops
import credstore
import protocol

PW = "Sahte:P@ss/wörd#7"                       # ':' '@' '/' '#' ve Türkçe karakter: kodlama ve sızıntı sınaması
WIN = pytest.mark.skipif(os.name != "nt", reason="Windows Credential Manager yalnız Windows'ta")


class MemStore:
    """Test dublörü (üretimde seçilemez). fail_put_at: n. yazımda hata (kısmi hata senaryosu)."""
    name = "test-memory"

    def __init__(self, fail_put_at=None, unavailable=False):
        self.d, self.puts, self.fail_put_at, self.unavailable = {}, 0, fail_put_at, unavailable

    def _chk(self, cid=None):
        if self.unavailable:
            raise credstore.CredentialError("store_unavailable", cid)

    def get(self, cid):
        self._chk(cid)
        return self.d.get(cid)

    def info(self, cid):
        if self.unavailable:
            return {"exists": None, "valid": False, "updated_at": None, "error": "store_unavailable"}
        return {"exists": cid in self.d, "valid": cid in self.d, "updated_at": "2026-11-22T00:00:00Z" if cid in self.d
                else None, "error": None}

    def put(self, cid, user, pw):
        self._chk(cid)
        self.puts += 1
        if self.fail_put_at == self.puts:
            raise credstore.CredentialError("store_error_write", cid)
        credstore.encode(cid, user, pw)
        self.d[cid] = (user, pw)

    def delete(self, cid):
        return self.d.pop(cid, None) is not None

    def list_ids(self):
        return sorted(self.d)


class Rec:
    """Enjekte edilen giriş/çıkış: yanıtlar sırayla; tüm çıktı tek metinde (sızıntı denetimi)."""

    def __init__(self, *answers, secrets=()):
        self.answers, self.secrets_, self.lines = list(answers), list(secrets), []

    def io(self):
        return credops.IO(ask=lambda p: self.answers.pop(0), secret=lambda p: self.secrets_.pop(0), out=self.lines.append)

    @property
    def text(self):
        return "\n".join(self.lines)


def assert_no_secret(*blobs):
    for b in blobs:
        for s in (PW, "Sahte", "P%40ss", "admin-kam"):
            assert s not in b, s


@pytest.fixture
def win():
    s = credstore.open_store()
    assert s.prefix.startswith("PPE-Detector-TEST-")
    yield s
    for cid in s.list_ids():
        s.delete(cid)


# ================================================================ gerçek Windows deposu
@WIN
def test_real_store_create_update_read_delete_and_metadata(win):
    assert win.get("kapi1") is None and win.info("kapi1")["exists"] is False
    win.put("kapi1", "admin-kam", PW)
    assert win.get("kapi1") == ("admin-kam", PW)
    i = win.info("kapi1")
    assert i["exists"] and i["valid"] and i["updated_at"].endswith("Z") and PW not in json.dumps(i)
    win.put("kapi1", "admin-kam", "yeni-parola")                       # rotasyon
    assert win.get("kapi1")[1] == "yeni-parola" and win.list_ids() == ["kapi1"]
    assert win.delete("kapi1") and not win.delete("kapi1") and win.get("kapi1") is None


@WIN
def test_real_store_corrupt_and_mismatched_records_fail_closed(win):
    win._put_blob("bozuk", "u", b"{yarim")
    win._put_blob("tasinmis", "u", credstore.encode("baska_kamera", "u", PW))   # başka kameranın kaydı bu hedefte
    for cid in ("bozuk", "tasinmis"):
        with pytest.raises(credstore.CredentialError) as e:
            win.get(cid)
        assert e.value.code == "credential_corrupt" and PW not in str(e.value)
        assert win.info(cid)["valid"] is False


@WIN
def test_real_store_limits_and_validation(win):
    with pytest.raises(credstore.CredentialError, match="password_too_long"):
        win.put("kapi1", "u", "x" * 3000)
    for bad in ("", "a b", "../x", "x" * 41):
        with pytest.raises(credstore.CredentialError, match="camera_id_invalid"):
            win.get(bad)
    with pytest.raises(credstore.CredentialError, match="password_invalid"):
        win.put("kapi1", "u", "")
    assert win.get("kapi1") is None


@WIN
def test_real_store_concurrent_updates_never_corrupt(win):
    def w(i):
        for k in range(20):
            win.put("kapi1", f"u{i}", f"parola-{i}-{k}")
    ts = [threading.Thread(target=w, args=(i,)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    user, pw = win.get("kapi1")                                       # son yazan kazanır; kayıt hep geçerli
    assert user.startswith("u") and pw.startswith(f"parola-{user[1:]}-")


@WIN
def test_namespace_isolation_does_not_see_other_namespaces(win, monkeypatch):
    win.put("kapi1", "u", PW)
    monkeypatch.setenv("PPE_CREDENTIAL_NAMESPACE", win.prefix.split("/")[0] + "-baska")
    other = credstore.open_store()
    assert other.get("kapi1") is None and other.list_ids() == []


def test_unsupported_platform_is_explicit(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(credstore.CredentialError, match="store_unsupported_platform"):
        credstore.open_store()


def test_error_codes_for_wrong_account_or_missing_profile_map_to_unavailable():
    """Gerçek ikinci Windows hesabı bu ortamda YOK (hesap oluşturulmadı): hata eşlemesi birim düzeyinde sınanır."""
    assert credstore.UNAVAILABLE_ERRORS[1312] == "no_logon_session" and 5 in credstore.UNAVAILABLE_ERRORS
    with pytest.raises(cc.ConfigError) as e:
        cc.store_credential("kapi1", MemStore(unavailable=True))
    assert e.value.code == "store_unavailable"


@WIN
def test_real_cli_migrate_then_other_process_reads_same_record(tmp_path, win):
    """Gerçek komut satırı + gerçek depo: yazan süreç biter, AYRI süreç (yeniden başlatma) aynı kaydı okur."""
    import subprocess
    det = Path(cc.__file__).parent
    env_path = tmp_path / ".env"
    env_path.write_text(f"CAMERA_CRED_kapi1=admin-kam:{PW}\n", encoding="utf-8")
    penv = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([sys.executable, str(det / "camconfig.py"), "migrate-credentials", "--env-file", str(env_path),
                        "--apply"], input="TAŞI\n", capture_output=True, text=True, encoding="utf-8", env=penv,
                       cwd=det, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert_no_secret(r.stdout, r.stderr)
    code = ("import credstore; s = credstore.open_store(); u, p = s.get('kapi1'); "
            f"print('OK' if (u, p) == ('admin-kam', {PW!r}) else 'FARKLI')")
    r2 = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=penv, cwd=det, timeout=60)
    assert r2.stdout.strip() == "OK", r2.stderr
    r3 = subprocess.run([sys.executable, str(det / "camconfig.py"), "credential-status"], capture_output=True,
                        text=True, encoding="utf-8", env=penv, cwd=det, timeout=60)
    assert "[kapi1] depo: var" in r3.stdout and "windows-credential-manager" in r3.stdout
    assert_no_secret(r3.stdout, r3.stderr)


# ================================================================ CLI: set / status / remove
def test_set_credential_hidden_prompt_verify_rotate_and_audit(tmp_path):
    s = MemStore()
    r = Rec("admin-kam", secrets=[PW, PW])
    assert credops.set_credential("kapi1", io=r.io(), store=s) == 0
    assert s.get("kapi1") == ("admin-kam", PW) and "Kaydedildi" in r.text
    r2 = Rec("hayır")
    assert credops.set_credential("kapi1", io=r2.io(), store=s) == 1 and "İptal" in r2.text      # rotasyon onaysız
    r3 = Rec("evet", "admin-kam", secrets=["yeni-parola-1", "yeni-parola-2"])
    assert credops.set_credential("kapi1", io=r3.io(), store=s) == 1 and s.get("kapi1")[1] == PW   # eşleşmedi
    r4 = Rec("evet", secrets=["yeni-parola-1", "yeni-parola-1"])
    assert credops.set_credential("kapi1", username="admin-kam", io=r4.io(), store=s) == 0
    audit = (Path(os.environ["PPE_CREDENTIAL_AUDIT_DIR"]) / "credential-audit.jsonl").read_text(encoding="utf-8")
    assert '"action": "set"' in audit and '"action": "rotate"' in audit
    assert_no_secret(r.text, r2.text, r3.text, r4.text, audit)
    assert "yeni-parola" not in audit + r4.text


def test_password_is_never_a_cli_argument():
    import argparse
    with pytest.raises(SystemExit):
        cc.main(["set-credential", "kapi1", "--password", "x"])
    assert not hasattr(argparse.Namespace(), "password")


def test_credential_status_shows_only_metadata(monkeypatch, tmp_path):
    s = MemStore()
    s.put("kapi1", "admin-kam", PW)
    monkeypatch.setenv("CAMERA_CRED_depo", f"admin-kam:{PW}")
    r = Rec()
    monkeypatch.setattr(credstore, "open_store", lambda: s)
    assert credops.credential_status(io=r.io(), store=s) == 0
    t = r.text.lower()                                   # Windows süreç ortamı adı büyük harfe çevirir (DEPO)
    assert "[kapi1] depo: var" in t and "[depo] depo: yok" in t and ".env düz metin: var" in t
    assert_no_secret(r.text)


def test_remove_requires_exact_id_and_warns_for_active_camera(tmp_path, monkeypatch):
    p = tmp_path / "cameras.json"
    p.write_text(json.dumps({"schema": cc.SCHEMA, "cameras": [{"camera_id": "kapi1", "name": "K", "scheme": "rtsp",
        "host": "10.0.5.1", "port": 554, "path": "/s", "enabled": True, "credential_required": True,
        "config_version": 1}]}), encoding="utf-8")
    monkeypatch.setenv("CAMERA_CONFIG_FILE", str(p))
    s = MemStore()
    s.put("kapi1", "u", PW)
    s.put("kapi2", "u", PW)
    r = Rec("kapi2")                                                 # yanlış kamera adı yazıldı
    assert credops.remove_credential("kapi1", io=r.io(), store=s) == 1 and s.get("kapi1")
    assert "ETKİN" in r.text and "geri alınamaz" in r.text
    r = Rec("kapi1")
    assert credops.remove_credential("kapi1", io=r.io(), store=s) == 0 and s.get("kapi1") is None
    assert s.get("kapi2") is not None                                # diğer kamera etkilenmedi
    assert credops.remove_credential("kapi1", io=Rec().io(), store=s) == 1


# ================================================================ .env geçişi
def env_file(tmp_path, extra=""):
    p = tmp_path / ".env"
    p.write_text("INGEST_TOKEN=tok\n# yorum\nCAMERA_CRED_kapi1=admin-kam:" + PW + "\n"
                 "CAMERA_CRED_depo=admin-kam:depo-parola-1\nCAMERA_CRED_bozuk=parolasiz\n"
                 "VIDEO_SOURCES=[eski]Eski=rtsp://admin-kam:gomulu@10.0.0.9/s,[dosya]videos/a.mp4\n" + extra,
                 encoding="utf-8")
    return p


def test_migrate_dry_run_reports_without_secrets_and_writes_nothing(tmp_path):
    p = env_file(tmp_path)
    s = MemStore()
    s.put("depo", "admin-kam", "farkli")
    before = p.read_bytes()
    r = Rec()
    assert credops.migrate(p, io=r.io(), store=s) == 1                       # hatalı kayıt var -> 1
    t = r.text
    assert "Bulunan CAMERA_CRED_* kaydı: 3" in t and "taşınacak: 1" in t and "çakışma (depoda farklı): 1" in t
    assert "hatalı: 1" in t and "[bozuk] invalid (format)" in t
    assert "adrese gömülü kimlik bilgisi: 1" in t and "#1 [eski] (açık kimlik)" in t and "HAZIR: depoya yazılacak" in t
    assert "KURU ÇALIŞTIRMA" in t and p.read_bytes() == before and s.puts == 1
    assert_no_secret(t)
    assert "gomulu" not in t and "depo-parola" not in t


def test_migrate_apply_verifies_keeps_env_and_is_idempotent(tmp_path):
    p = env_file(tmp_path).read_text(encoding="utf-8").replace("CAMERA_CRED_bozuk=parolasiz\n", "")
    (tmp_path / ".env").write_text(p, encoding="utf-8")
    env = tmp_path / ".env"
    before = env.read_bytes()
    s = MemStore()
    r = Rec("TAŞI")
    assert credops.migrate(env, apply=True, io=r.io(), store=s) == 0, r.text
    assert s.get("kapi1") == ("admin-kam", PW) and s.get("depo") == ("admin-kam", "depo-parola-1")
    assert env.read_bytes() == before and "DEĞİŞMEDİ" in r.text and "doğrulandı" in r.text
    reports = list(Path(os.environ["PPE_CREDENTIAL_AUDIT_DIR"]).glob("credential-migration-*.json"))
    assert reports
    for rp in reports:
        assert_no_secret(rp.read_text(encoding="utf-8"))
    r2 = Rec()
    assert credops.migrate(env, apply=True, io=r2.io(), store=s) == 0 and "Yapılacak işlem yok" in r2.text
    assert_no_secret(r.text, r2.text)


def test_migrate_partial_failure_rolls_back_store_and_keeps_env(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"CAMERA_CRED_a1=u:{PW}\nCAMERA_CRED_a2=u:p2\nCAMERA_CRED_a3=u:p3\n", encoding="utf-8")
    before = env.read_bytes()
    s = MemStore(fail_put_at=3)
    s.d["a2"] = ("u", "eski")                                        # çakışma: --replace-existing ile değiştirilecek
    r = Rec("TAŞI")
    assert credops.migrate(env, apply=True, replace_existing=True, io=r.io(), store=s) == 2
    assert s.d == {"a2": ("u", "eski")}                              # yeni yazılan silindi, değiştirilen geri geldi
    assert env.read_bytes() == before and "geri alındı" in r.text
    assert_no_secret(r.text)


def test_migrate_conflict_refused_without_flag_and_cancel(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"CAMERA_CRED_a1=u:{PW}\n", encoding="utf-8")
    s = MemStore()
    s.d["a1"] = ("u", "farkli")
    assert credops.migrate(env, apply=True, io=Rec().io(), store=s) == 1 and s.d["a1"] == ("u", "farkli")
    s.d.clear()
    r = Rec("hayır")
    assert credops.migrate(env, apply=True, io=r.io(), store=s) == 1 and s.d == {} and "İptal" in r.text


def test_missing_credentials_for_managed_cameras_are_listed(tmp_path, monkeypatch):
    p = tmp_path / "cameras.json"
    p.write_text(json.dumps({"schema": cc.SCHEMA, "cameras": [
        {"camera_id": c, "name": "K", "scheme": "rtsp", "host": f"10.0.5.{i}", "port": 554, "path": "/s",
         "enabled": True, "credential_required": True, "config_version": 1} for i, c in enumerate(("kapi1", "kule"))]}),
        encoding="utf-8")
    monkeypatch.setenv("CAMERA_CONFIG_FILE", str(p))
    env = tmp_path / ".env"
    env.write_text(f"CAMERA_CRED_kapi1=u:{PW}\n", encoding="utf-8")
    r = Rec()
    credops.migrate(env, io=r.io(), store=MemStore())
    assert "HİÇBİR kaynakta olmayan etkin yönetilen kamera: kule" in r.text


# ================================================================ düz metin temizliği
def test_clean_env_requires_store_mode_and_identical_records(tmp_path):
    env = env_file(tmp_path).read_text(encoding="utf-8").replace("CAMERA_CRED_bozuk=parolasiz\n", "")
    p = tmp_path / ".env"
    p.write_text(env, encoding="utf-8")
    s = MemStore()
    r = Rec()
    assert credops.clean_env(p, apply=True, io=r.io(), store=s) == 1 and "SAĞLANMADI" in r.text
    assert "CAMERA_CREDENTIAL_SOURCE=store yok" in r.text and "'kapi1' depoda yok" in r.text
    assert p.read_text(encoding="utf-8") == env


def test_clean_env_removes_only_credential_lines_without_backup(tmp_path):
    body = (f"INGEST_TOKEN=tok\r\n# yorum CAMERA_CRED_yorum kalır\r\nCAMERA_CREDENTIAL_SOURCE=store\r\n"
            f"CAMERA_CRED_kapi1=admin-kam:{PW}\r\n  CAMERA_CRED_depo = admin-kam:d2\r\nDEVICE=0\r\n")
    p = tmp_path / ".env"
    p.write_bytes(body.encode("utf-8"))
    (tmp_path / ".env.old").write_text("x", encoding="utf-8")
    s = MemStore()
    s.put("kapi1", "admin-kam", PW)
    s.put("depo", "admin-kam", "d2")
    files_before = sorted(x.name for x in tmp_path.iterdir())
    r = Rec("SİL")
    assert credops.clean_env(p, apply=True, io=r.io(), store=s) == 0, r.text
    assert p.read_bytes().decode("utf-8") == ("INGEST_TOKEN=tok\r\n# yorum CAMERA_CRED_yorum kalır\r\n"
                                              "CAMERA_CREDENTIAL_SOURCE=store\r\nDEVICE=0\r\n")
    assert sorted(x.name for x in tmp_path.iterdir()) == files_before          # yedek/geçici dosya kalmadı
    assert ".env.old" in r.text                                              # envanter: yalnız ad
    assert_no_secret(r.text)


# ================================================================ dedektör entegrasyonu
def cams_file(tmp_path, *cams):
    p = tmp_path / "cameras.json"
    p.write_text(json.dumps({"schema": cc.SCHEMA, "cameras": [
        {"camera_id": cid, "name": f"Kamera {cid}", "scheme": "rtsp", "host": f"10.0.5.{i + 1}", "port": 554,
         "path": "/s", "enabled": True, "credential_required": req, "config_version": 2}
        for i, (cid, req) in enumerate(cams)]}), encoding="utf-8")
    return p


def test_store_mode_main_holds_no_password_and_worker_injects_its_own(tmp_path, monkeypatch):
    s = MemStore()
    s.put("kapi1", "admin-kam", PW)
    s.put("kule", "admin-kam", "kule-parola")
    p = cams_file(tmp_path, ("kapi1", True), ("kule", True), ("acik", False))
    env = {"CAMERA_CREDENTIAL_SOURCE": "store", "CAMERA_CRED_kapi1": "eski:duz-metin"}   # .env'e DÜŞÜLMEZ
    monkeypatch.delenv(cc.STORE_ENV, raising=False)
    items, versions = cc.load_sources(p, env, store=s)
    assert all("@" not in it for it in items) and versions == {"kapi1": 2, "kule": 2, "acik": 2}
    assert json.loads(os.environ[cc.STORE_ENV]) == ["kapi1", "kule"]
    src = protocol.camera_entries(items)[0][0][2]
    url = cc.worker_source("kapi1", src, store=s)
    assert url == "rtsp://admin-kam:Sahte%3AP%40ss%2Fw%C3%B6rd%237@10.0.5.1:554/s"
    assert "kule-parola" not in url and "duz-metin" not in url                # doğru kameraya doğru kayıt
    assert cc.worker_source("acik", "rtsp://10.0.5.3:554/s", store=s) == "rtsp://10.0.5.3:554/s"
    assert PW not in protocol.redact_source(url) and "admin-kam" not in protocol.redact_text(f"hata {url}")


def test_store_mode_fail_closed_no_env_fallback_no_anonymous(tmp_path, monkeypatch):
    p = cams_file(tmp_path, ("kapi1", True))
    env = {"CAMERA_CREDENTIAL_SOURCE": "store", "CAMERA_CRED_kapi1": f"admin-kam:{PW}"}
    for store, code in ((MemStore(), "credential_missing"), (MemStore(unavailable=True), "store_unavailable")):
        with pytest.raises(cc.ConfigError) as e:
            cc.load_sources(p, env, store=store)
        assert e.value.code == code and PW not in str(e.value)
    cc.publish_store_cameras(["kapi1"])
    with pytest.raises(cc.ConfigError, match="credential_missing"):           # kayıt sonradan silindi
        cc.worker_source("kapi1", "rtsp://10.0.5.1:554/s", store=MemStore())
    with pytest.raises(cc.ConfigError, match="credential_source_invalid"):
        cc.credential_source({"CAMERA_CREDENTIAL_SOURCE": "plaintext"})


def test_env_mode_unchanged_and_env_scrubbed_after_startup(tmp_path, monkeypatch):
    import detector as d
    p = cams_file(tmp_path, ("kapi1", True))
    monkeypatch.setattr(d.sys, "argv", ["detector.py"])
    monkeypatch.setenv("CAMERA_CONFIG_FILE", str(p))
    monkeypatch.setenv("CAMERA_CRED_kapi1", f"admin-kam:{PW}")
    entries = d.parse_sources()
    assert "admin-kam:" in entries[0][2]                                     # env modu: 06-C davranışı
    assert not [k for k in os.environ if k.upper().startswith("CAMERA_CRED_")]   # ortamdan temizlendi
    assert json.loads(os.environ[cc.STORE_ENV]) == []


def test_parse_sources_store_mode_with_real_detector_module(tmp_path, monkeypatch, capsys):
    import detector as d
    s = MemStore()
    s.put("kapi1", "admin-kam", PW)
    monkeypatch.setattr(credstore, "open_store", lambda: s)
    p = cams_file(tmp_path, ("kapi1", True))
    monkeypatch.setattr(d.sys, "argv", ["detector.py"])
    monkeypatch.setenv("CAMERA_CONFIG_FILE", str(p))
    monkeypatch.setenv("CAMERA_CREDENTIAL_SOURCE", "store")
    monkeypatch.setenv("CAMERA_CRED_kapi1", "eski:duz")
    entries = d.parse_sources()
    out = capsys.readouterr().out
    assert entries[0][2] == "rtsp://10.0.5.1:554/s" and "düz metin kamera kimlik bilgisi" in out
    assert "eski" not in out and "duz" not in out


def test_worker_fails_closed_before_opening_outbox_or_model(monkeypatch):
    import detector as d
    calls = []

    class Tel:
        def set_output(self, p): pass
        def start_flusher(self): pass
        def open_failed(self, reason): calls.append(reason)
    monkeypatch.setattr(d.telemetry, "for_camera", lambda *a, **k: Tel())
    monkeypatch.setattr(d, "_make_sender", lambda *a: calls.append("outbox") or None)
    monkeypatch.setattr(credstore, "open_store", lambda: MemStore())
    cc.publish_store_cameras(["kapi1"])
    try:
        with pytest.raises(SystemExit) as e:
            d._stream_worker_locked("kapi1", "Kapı", "rtsp://10.0.5.1:554/s", threading.Event())
    finally:
        cc.publish_store_cameras([])
    assert e.value.code == 2 and calls == ["credential_unavailable"]          # outbox/model hiç açılmadı


def test_sync_in_store_mode_validates_against_store_and_writes_no_secret(tmp_path, monkeypatch):
    from tests.test_camconfig import FakeDash, cam
    s = MemStore()
    s.put("kapi1", "admin-kam", PW)
    monkeypatch.setattr(credstore, "open_store", lambda: s)
    d = FakeDash([cam(), cam("kule", host="10.0.5.23")])
    try:
        lines = []
        env = {"CAMERA_CREDENTIAL_SOURCE": "store"}
        rc = cc.sync(tmp_path / "c.json", env=env, out=lines.append, url=d.url, token="t")
        assert rc == 1 and d.reports[-1]["cameras"]["kule"]["reason"] == "credential_missing"
        assert "set-credential" in "\n".join(lines)
        s.put("kule", "admin-kam", "kule-p")
        assert cc.sync(tmp_path / "c.json", env=env, out=lines.append, url=d.url, token="t") == 0
        raw = (tmp_path / "c.json").read_text(encoding="utf-8")
        assert_no_secret(raw, "\n".join(lines), json.dumps(d.reports))
        assert "kule-p" not in raw
    finally:
        d.close()
