"""FAZ 06-D.1: VIDEO_SOURCES / SOURCE_n içinde adrese gömülü kamera kimlik bilgisinin güvenli depoya geçişi.

Ayrıştırma (gerçek urllib + dedektörün kaynak/kimlik kuralları), kuru çalıştırma, kimlik eşleştirme, uygulama/geri alma,
adres temizliği (atomik, yedeksiz, doğrulamalı), dedektör store modu (ana süreç parolasız, kamera süreci kendi kaydı,
fail-closed), kamera kilidi kimliği ve GERÇEK OpenCV/FFmpeg ile sahte RTSP sunucusuna giden kimlik bilgisi.
Yalnız SAHTE kimlik bilgileri; gerçek .env, gerçek depo ad alanı ve gerçek kameralar kullanılmaz."""
import base64
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import quote

import pytest

import camconfig as cc
import camlock
import credops
import credstore
import protocol
from tests.test_credentials import WIN, MemStore, Rec

PW = "Sahte:P@ss/wörd#7"                       # ':' '@' '/' '#' ve Türkçe harf -> adreste yüzde kodlu
PW2 = "Sahte-ikinci!$"                         # alt ayraçlar kodlanmadan (adreste olduğu gibi)
ENC = quote(PW, safe="")
SECRETS = (PW, ENC, PW2, "Sahte", "admin-kam", "op-kam")


def no_secret(*blobs):
    for b in blobs:
        for s in SECRETS:
            assert s not in b, s


def env_text(extra="", sources=None):
    sources = sources if sources is not None else (
        f"VIDEO_SOURCES=[giris]Giriş kapısı=rtsp://admin-kam:{ENC}@10.0.0.5:554/s?channel=1&subtype=0,"
        f"[dosya]videos/a.mp4\n"
        f"SOURCE_2=rtsp://op-kam:{PW2}@[fd00::7]:8554/live\n")
    return "INGEST_TOKEN=tok\n# yorum satırı\nDASHBOARD_URL=http://localhost:8000\n" + sources + extra


def write_env(tmp_path, text):
    p = tmp_path / ".env"
    p.write_bytes(text.encode("utf-8"))
    return p


# ================================================================ ayrıştırma
@pytest.mark.parametrize("src,clean,user,pw", [
    (f"rtsp://admin-kam:{ENC}@10.0.0.5:554/s?channel=1", "rtsp://10.0.0.5:554/s?channel=1", "admin-kam", PW),
    (f"rtsp://op-kam:{PW2}@[fd00::7]:8554/live", "rtsp://[fd00::7]:8554/live", "op-kam", PW2),         # IPv6
    ("rtsps://a%40b:p%25x@kamera.site.local/h264/ch1#f", "rtsps://kamera.site.local/h264/ch1#f", "a@b", "p%x"),
    ("RTSP://u:p@CAM-1.Local:10554/A/B", "RTSP://CAM-1.Local:10554/A/B", "u", "p"),                    # büyük harf
])
def test_split_embedded_keeps_host_port_path_query_bytes(src, clean, user, pw):
    assert cc.split_embedded(src) == (clean, user, pw)


@pytest.mark.parametrize("src,code", [
    ("rtsp://u:p@cam/s?token=abc", "query_secret_unsupported"),
    ("rtsp://cam/s?user=admin&password=x", "query_secret_unsupported"),
    ("rtsp://u:p@q@cam/s", "userinfo_ambiguous"),
    ("rtsp://:p@cam/s", "username_missing"),
    ("rtsp://u@cam/s", "password_missing"),
    ("rtsp://u:@cam/s", "password_missing"),
    ("rtsp://u:p@cam:99999/s", "port_invalid"),
    ("rtsp://u:%FF%FE@cam/s", "encoding_invalid"),
    ("rtsp://u:a%0Ab@cam/s", "credential_invalid"),
    ("http://u:p@cam/mjpg", "scheme_unsupported"),
    ("rtsp://u:p@ca_m!/s", "host_invalid"),
    ("rtsp://u:p@[fd00::1/s", "url_invalid"),
])
def test_split_embedded_refuses_ambiguous_or_unsupported_without_leaking(src, code):
    with pytest.raises(cc.ConfigError) as e:
        cc.split_embedded(src)
    assert e.value.code == code and "p@" not in str(e.value) and "abc" not in str(e.value)


def test_env_source_items_matches_detector_order():
    env = {"VIDEO_SOURCES": " a , ,b", "SOURCE_10": "s10", "YOUTUBE_2": "y2", "SOURCE_2": "s2", "SOURCE_X": "x",
           "SOURCE_3": "  "}
    assert cc.env_source_items(env) == ["a", "b", "s2", "y2", "s10"]


# ================================================================ kuru çalıştırma ve eşleştirme
def test_dry_run_counts_and_never_shows_secrets(tmp_path):
    p = write_env(tmp_path, env_text())
    before, s = p.read_bytes(), MemStore()
    r = Rec()
    assert credops.migrate(p, io=r.io(), store=s) == 1                  # cam3 kimliği onaysız -> elle müdahale
    t = r.text
    assert "toplam kamera 3" in t and "adrese gömülü kimlik bilgisi: 2" in t and "taşınmaya hazır: 1" in t
    assert "elle müdahale: 1" in t and "belirsiz eşleşme: 1" in t and "depoda karşılığı olan: 0" in t
    assert "#1 [giris] (açık kimlik)  rtsp://***@10.0.0.5:554/s?channel=1&subtype=0" in t
    assert "#3 [cam3] (SIRADAN türetilmiş kimlik)" in t and "--confirm-id" in t
    assert "KURU ÇALIŞTIRMA" in t and p.read_bytes() == before and s.d == {} and s.puts == 0
    no_secret(t)


def test_implicit_ids_require_operator_confirmation_and_typos_are_refused(tmp_path):
    p = write_env(tmp_path, env_text())
    s = MemStore()
    r = Rec("TAŞI")
    assert credops.migrate(p, apply=True, io=r.io(), store=s, confirm_ids=["cam2"]) == 1   # cam2 = dosya, gömülü değil
    assert "--confirm-id cam2" in r.text and s.d == {}
    r = Rec("TAŞI")
    assert credops.migrate(p, apply=True, io=r.io(), store=s, confirm_ids=["cam3"]) == 0
    assert s.d == {"giris": ("admin-kam", PW), "cam3": ("op-kam", PW2)}   # doğru kameraya doğru (çözülmüş) değer
    no_secret(r.text)


@pytest.mark.parametrize("sources,detail", [
    ("VIDEO_SOURCES=[a]A=rtsp://admin-kam:x1@10.0.0.5/s,[b]B=rtsp://admin-kam:x2@10.0.0.5:554/s/\n", "duplicate_source"),
    ("VIDEO_SOURCES=[kapi1]A=rtsp://admin-kam:x1@10.0.0.5/s\nCAMERA_CRED_kapi1=admin-kam:baska\n", "ambiguous_credential"),
    ("VIDEO_SOURCES=[kapi1]A=rtsp://admin-kam:x1@10.0.0.5/s\nSTORE_CREDENTIAL_CAMERAS=kapi1\n", "declared_but_embedded"),
])
def test_ambiguous_matches_are_never_migrated(tmp_path, sources, detail):
    p = write_env(tmp_path, env_text(sources=sources))
    s = MemStore()
    r = Rec("TAŞI")
    rc = credops.migrate(p, apply=True, io=r.io(), store=s)
    assert detail in json.dumps(credops.migration_plan(p, s)["legacy"]) and rc in (0, 1)
    assert not any(v[1] in ("x1", "x2") for v in s.d.values())          # gömülü değer hiçbir kayda yazılmadı
    no_secret(r.text)


def test_managed_camera_id_conflict_and_duplicate_ids_block(tmp_path, monkeypatch):
    from tests.test_credentials import cams_file
    cams = cams_file(tmp_path, ("kapi1", True))
    monkeypatch.setenv("CAMERA_CONFIG_FILE", str(cams))
    p = write_env(tmp_path, env_text(sources="VIDEO_SOURCES=[kapi1]A=rtsp://admin-kam:x1@10.0.0.9/s\n"))
    lg = credops.migration_plan(p, MemStore())["legacy"]
    assert lg["entries"][0]["detail"] == "id_conflicts_managed"
    monkeypatch.delenv("CAMERA_CONFIG_FILE")
    p = write_env(tmp_path, env_text(sources="VIDEO_SOURCES=[a]A=rtsp://u:x1@h1/s,[a]B=rtsp://u:x2@h2/s\n"))
    s, r = MemStore(), Rec("TAŞI")
    assert credops.migrate(p, apply=True, io=r.io(), store=s) == 1 and s.d == {}
    assert "source_list_invalid: a" in r.text and "yinelenen kimlik: 1" in r.text


def test_unsupported_formats_reported_blocked_others_still_migrate(tmp_path):
    srcs = ("VIDEO_SOURCES=[tok]T=rtsp://10.0.0.8/s?token=gizli-token,[ok]O=rtsp://admin-kam:x1@10.0.0.9/s,"
            "[cift]C=rtsp://u:p@q@10.0.0.7/s,[web]W=http://u:p@10.0.0.6/mjpg\n")
    p = write_env(tmp_path, env_text(sources=srcs))
    s, r = MemStore(), Rec("TAŞI")
    assert credops.migrate(p, apply=True, io=r.io(), store=s) == 0
    assert s.d == {"ok": ("admin-kam", "x1")}
    t = r.text
    assert "desteklenmeyen biçim: 3" in t and "query_secret" not in t       # metin açıklaması gösterilir, kod değil
    assert "token/parola" in t and "birden fazla '@'" in t and "rtsp/rtsps dışı" in t
    assert "gizli-token" not in t and "TAŞINMADI" in t
    no_secret(t)


# ================================================================ uygulama, çakışma, geri alma, tekrar
def test_apply_writes_report_without_secrets_keeps_env_and_second_run_is_noop(tmp_path):
    p = write_env(tmp_path, env_text())
    before, s = p.read_bytes(), MemStore()
    r = Rec("TAŞI")
    assert credops.migrate(p, apply=True, io=r.io(), store=s, confirm_ids=["cam3"]) == 0
    assert p.read_bytes() == before and "DEĞİŞMEDİ" in r.text
    rep = sorted(credops.audit_dir().glob("credential-migration-*.json"))[-1].read_text(encoding="utf-8")
    audit = (credops.audit_dir() / "credential-audit.jsonl").read_text(encoding="utf-8")
    no_secret(r.text, rep, audit)
    assert json.loads(rep)["legacy"]["counts"]["ready"] == 2
    puts = s.puts
    r = Rec()
    assert credops.migrate(p, apply=True, io=r.io(), store=s, confirm_ids=["cam3"]) == 0
    assert "Yapılacak işlem yok" in r.text and s.puts == puts                # mükerrer/bozuk kayıt üretmez


def test_conflicting_store_record_needs_flag_and_is_replaced_consciously(tmp_path):
    p = write_env(tmp_path, env_text())
    s = MemStore()
    s.put("giris", "admin-kam", "eski-parola")
    r = Rec()
    assert credops.migrate(p, apply=True, io=r.io(), store=s, confirm_ids=["cam3"]) == 1
    assert "--replace-existing" in r.text and s.d == {"giris": ("admin-kam", "eski-parola")}
    r = Rec("TAŞI")
    assert credops.migrate(p, apply=True, replace_existing=True, io=r.io(), store=s, confirm_ids=["cam3"]) == 0
    assert s.d["giris"] == ("admin-kam", PW)


def test_partial_failure_restores_previous_and_never_deletes_preexisting_records(tmp_path):
    p = write_env(tmp_path, env_text())
    s = MemStore()
    s.put("giris", "admin-kam", "eski-parola")                              # önceden var olan geçerli kayıtlar
    s.put("baska", "u", "dokunulmaz")
    before = p.read_bytes()
    r = Rec("TAŞI")
    s.fail_put_at = s.puts + 2                        # sıra: cam3 (yeni) yazılır, giris (çakışma) yazımı HATA
    assert credops.migrate(p, apply=True, replace_existing=True, io=r.io(), store=s, confirm_ids=["cam3"]) == 2
    assert s.d == {"giris": ("admin-kam", "eski-parola"), "baska": ("u", "dokunulmaz")}   # cam3 geri silindi
    assert p.read_bytes() == before and "geri alındı" in r.text
    no_secret(r.text)


# ================================================================ adres temizliği (sanitization)
def migrated(tmp_path, text, confirm=("cam3",)):
    p = write_env(tmp_path, text)
    s = MemStore()
    assert credops.migrate(p, apply=True, io=Rec("TAŞI").io(), store=s, confirm_ids=list(confirm)) == 0
    return p, s


def test_sanitize_requires_store_mode_and_dry_run_changes_nothing(tmp_path):
    p, s = migrated(tmp_path, env_text())
    r = Rec()
    assert credops.clean_env(p, io=r.io(), store=s, confirm_ids=["cam3"]) == 1
    assert "CAMERA_CREDENTIAL_SOURCE=store yok" in r.text
    p, s = migrated(tmp_path, env_text("CAMERA_CREDENTIAL_SOURCE=store\n"))
    before = p.read_bytes()
    r = Rec()
    assert credops.clean_env(p, io=r.io(), store=s, confirm_ids=["cam3"]) == 0
    assert "KURU ÇALIŞTIRMA" in r.text and p.read_bytes() == before and "SABİTLENECEK: cam3" in r.text
    no_secret(r.text)


def test_sanitize_apply_preserves_ids_labels_components_and_other_lines(tmp_path):
    text = env_text("CAMERA_CREDENTIAL_SOURCE=store\nMODEL_PATH=models/best.pt\n").replace("\n", "\r\n")
    p, s = migrated(tmp_path, text)
    old_ents = protocol.camera_entries(cc.env_source_items(credops._source_env(text)))[0]
    files_before = sorted(x.name for x in tmp_path.iterdir())
    r = Rec("SİL")
    assert credops.clean_env(p, apply=True, io=r.io(), store=s, confirm_ids=["cam3"]) == 0, r.text
    new = p.read_bytes().decode("utf-8")
    assert sorted(x.name for x in tmp_path.iterdir()) == files_before       # .bak / tmp / kopya YOK
    no_secret(new, r.text)
    assert "VIDEO_SOURCES=[giris]Giriş kapısı=rtsp://10.0.0.5:554/s?channel=1&subtype=0,[dosya]videos/a.mp4\r\n" in new
    assert "SOURCE_2=[cam3]Kamera 3=rtsp://[fd00::7]:8554/live\r\n" in new
    assert new.endswith("STORE_CREDENTIAL_CAMERAS=giris,cam3\r\n") and "\n" not in new.replace("\r\n", "")
    old_lines = [ln for ln in text.split("\r\n") if not ln.startswith(("VIDEO_SOURCES", "SOURCE_2"))]
    assert all(ln in new.split("\r\n") for ln in old_lines)                 # diğer satırlar bayt bayt aynı
    env = credops._source_env(new)
    ents = protocol.camera_entries(cc.env_source_items(env))[0]
    assert [(c, n) for c, n, _ in ents] == [(c, n) for c, n, _ in old_ents]   # kimlik + etiket + sıra aynı
    assert cc.legacy_store_cameras(ents, env, s) == ["giris", "cam3"]
    for (cid, _n, old_src), (_c, _m, new_src) in zip(old_ents, ents):        # kamera süreci eşdeğer adresi kurar
        if cid != "dosya":
            cc.publish_store_cameras(["giris", "cam3"])
            try:
                built = cc.worker_source(cid, new_src, store=s)
            finally:
                cc.publish_store_cameras([])
            assert cc.split_embedded(built)[1:] == cc.split_embedded(old_src)[1:]
            assert cc.split_embedded(built)[0] == new_src
    # tekrar: dönüştürülecek bir şey kalmadı
    assert credops.clean_env(p, apply=True, io=Rec().io(), store=s) == 0


def test_sanitize_single_camera_leaves_others_and_camera_cred_lines(tmp_path):
    text = env_text("CAMERA_CREDENTIAL_SOURCE=store\nCAMERA_CRED_kapi9=admin-kam:x9\n")
    p, s = migrated(tmp_path, text)
    r = Rec("SİL")
    assert credops.clean_env(p, apply=True, io=r.io(), store=s, cameras=["giris"]) == 0, r.text
    new = p.read_text(encoding="utf-8")
    assert "rtsp://10.0.0.5:554/s" in new and f"op-kam:{PW2}@[fd00::7]" in new and "CAMERA_CRED_kapi9=" in new
    assert "STORE_CREDENTIAL_CAMERAS=giris\n" in new and "#3 [cam3] DEĞİŞMEYECEK" in r.text
    r = Rec("SİL")                                                          # ikinci kamera: mevcut satıra eklenir
    assert credops.clean_env(p, apply=True, io=r.io(), store=s, confirm_ids=["cam3"], cameras=["cam3"]) == 0
    new = p.read_text(encoding="utf-8")
    assert "STORE_CREDENTIAL_CAMERAS=giris,cam3\n" in new and new.count("STORE_CREDENTIAL_CAMERAS") == 1
    assert "CAMERA_CRED_kapi9=" in new and PW2 not in new


def test_sanitize_refuses_when_store_differs_or_missing_and_keeps_file(tmp_path):
    p, s = migrated(tmp_path, env_text("CAMERA_CREDENTIAL_SOURCE=store\n"))
    s.d["giris"] = ("admin-kam", "rotasyon-sonrasi")                         # depo adresle artık aynı değil
    del s.d["cam3"]
    before = p.read_bytes()
    r = Rec("SİL")
    assert credops.clean_env(p, apply=True, io=r.io(), store=s, confirm_ids=["cam3"]) == 1
    assert p.read_bytes() == before and "önce migrate-credentials --apply" in r.text


def test_sanitize_quoted_value_and_verification_failure_keeps_file(tmp_path, monkeypatch):
    text = env_text("CAMERA_CREDENTIAL_SOURCE=store\n", sources=(
        f"VIDEO_SOURCES = \"[giris]Giriş=rtsp://admin-kam:{ENC}@10.0.0.5/s\"  \n"))
    p, s = migrated(tmp_path, text, confirm=())
    before = p.read_bytes()
    monkeypatch.setattr(cc, "legacy_store_cameras", lambda *a, **k: (_ for _ in ()).throw(
        cc.ConfigError("credential_missing", "giris")))
    r = Rec("SİL")
    assert credops.clean_env(p, apply=True, io=r.io(), store=s) == 2
    assert p.read_bytes() == before and "dosya DEĞİŞMEDİ" in r.text
    monkeypatch.undo()
    r = Rec("SİL")
    assert credops.clean_env(p, apply=True, io=r.io(), store=s) == 0
    assert 'VIDEO_SOURCES = "[giris]Giriş=rtsp://10.0.0.5/s"  \n' in p.read_text(encoding="utf-8")


def test_atomic_replace_failure_keeps_original_or_places_verified_content(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("ReplaceFileW yalnız Windows'ta")
    p = tmp_path / ".env"
    p.write_text("A=1\n", encoding="utf-8")

    monkeypatch.setattr(credops.time, "sleep", lambda s: None)
    real_replace, calls = credops._os_replace_file, []

    def fail_intact(dst, src):
        calls.append(1)
        raise OSError(1175, "ReplaceFileW")                               # ERROR_UNABLE_TO_REMOVE_REPLACED
    monkeypatch.setattr(credops, "_os_replace_file", fail_intact)
    with pytest.raises(OSError):
        credops._replace_preserving_acl(p, "A=2\n")
    assert len(calls) == credops.REPLACE_ATTEMPTS                           # geçici hata: sınırlı yeniden deneme
    assert p.read_text(encoding="utf-8") == "A=1\n" and sorted(x.name for x in tmp_path.iterdir()) == [".env"]

    def fail_once_then_ok(dst, src):                                       # tarayıcı dosyayı kısa süre açık tuttu
        calls.append(2)
        if calls.count(2) == 1:
            raise OSError(32, "ReplaceFileW")                             # ERROR_SHARING_VIOLATION
        real_replace(dst, src)
    monkeypatch.setattr(credops, "_os_replace_file", fail_once_then_ok)
    assert credops._replace_preserving_acl(p, "A=2\n") == "acl_preserved" and p.read_text(encoding="utf-8") == "A=2\n"

    def fail_permanent(dst, src):
        calls.append(3)
        raise OSError(1, "ReplaceFileW")                                  # kalıcı hata: yeniden denenmez
    monkeypatch.setattr(credops, "_os_replace_file", fail_permanent)
    with pytest.raises(OSError):
        credops._replace_preserving_acl(p, "A=9\n")
    assert calls.count(3) == 1 and p.read_text(encoding="utf-8") == "A=2\n"

    def fail_after_delete(dst, src):                                       # ERROR_UNABLE_TO_MOVE_REPLACEMENT
        os.remove(dst)
        raise OSError(1176, "ReplaceFileW")
    monkeypatch.setattr(credops, "_os_replace_file", fail_after_delete)
    assert credops._replace_preserving_acl(p, "A=3\n") == "acl_inherited"
    assert p.read_text(encoding="utf-8") == "A=3\n" and sorted(x.name for x in tmp_path.iterdir()) == [".env"]
    monkeypatch.undo()
    assert credops._replace_preserving_acl(p, "A=4\n") == "acl_preserved" and p.read_text(encoding="utf-8") == "A=4\n"


def test_clean_env_reports_os_error_and_file_unchanged(tmp_path, monkeypatch):
    p, s = migrated(tmp_path, env_text("CAMERA_CREDENTIAL_SOURCE=store\n"))
    before = p.read_bytes()
    monkeypatch.setattr(credops, "_replace_preserving_acl", lambda *a: (_ for _ in ()).throw(OSError(5, "x")))
    r = Rec("SİL")
    assert credops.clean_env(p, apply=True, io=r.io(), store=s, confirm_ids=["cam3"]) == 2
    assert p.read_bytes() == before and "dosya DEĞİŞMEDİ" in r.text


# ================================================================ dedektör store modu
def legacy_env(monkeypatch, store, mode="store", declared="giris", src="rtsp://10.0.0.5:554/s?channel=1"):
    import detector as d
    monkeypatch.setattr(d.sys, "argv", ["detector.py"])
    monkeypatch.setattr(credstore, "open_store", lambda: store)
    monkeypatch.delenv("CAMERA_CONFIG_FILE", raising=False)
    monkeypatch.setenv("VIDEO_SOURCES", f"[giris]Giriş={src},[eski]Eski=rtsp://admin-kam:x1@10.0.0.9/s")
    monkeypatch.setenv("CAMERA_CREDENTIAL_SOURCE", mode)
    monkeypatch.setenv("STORE_CREDENTIAL_CAMERAS", declared)
    return d


def test_detector_store_mode_main_holds_no_password_worker_injects_only_its_own(monkeypatch, capsys):
    s = MemStore()
    s.put("giris", "admin-kam", PW)
    s.put("eski", "admin-kam", "yanlis-kamera")
    d = legacy_env(monkeypatch, s)
    try:
        entries = d.parse_sources()
        out = capsys.readouterr().out
        assert entries[0] == ("giris", "Giriş", "rtsp://10.0.0.5:554/s?channel=1")
        assert json.loads(os.environ[cc.STORE_ENV]) == ["giris"]
        assert "1 kaynak adresinde hâlâ gömülü kimlik bilgisi" in out and "x1" not in out
        url = cc.worker_source("giris", entries[0][2])
        assert url == f"rtsp://admin-kam:{ENC}@10.0.0.5:554/s?channel=1" and "yanlis" not in url
        assert cc.worker_source("eski", entries[1][2]) == entries[1][2]      # bildirilmemiş kamera: dokunulmaz
        assert PW not in protocol.redact_text(f"bağlantı hatası {url}") and ENC not in protocol.redact_source(url)
    finally:
        cc.publish_store_cameras([])


@pytest.mark.parametrize("kw,code", [
    ({}, "credential_missing"),
    ({"mode": "env"}, "store_cameras_require_store_mode"),
    ({"declared": "girsi"}, "store_camera_unknown"),
    ({"src": "rtsp://admin-kam:x1@10.0.0.5:554/s"}, "source_has_userinfo"),
    ({"declared": "giris,giris"}, "store_cameras_invalid"),
])
def test_detector_fails_closed_at_startup_without_fallback(monkeypatch, kw, code):
    d = legacy_env(monkeypatch, MemStore(), **kw)
    monkeypatch.setenv("CAMERA_CRED_giris", "admin-kam:duz-metin")          # .env'e DÜŞÜLMEZ
    try:
        with pytest.raises(cc.ConfigError) as e:
            d.parse_sources()
    finally:
        cc.publish_store_cameras([])
    assert e.value.code == code and "duz-metin" not in str(e.value)


def test_store_unavailable_at_startup_and_worker_fails_closed_before_outbox(monkeypatch):
    d = legacy_env(monkeypatch, MemStore(unavailable=True))
    with pytest.raises(cc.ConfigError, match="store_unavailable"):
        d.parse_sources()
    calls = []

    class Tel:
        def set_output(self, p): pass
        def start_flusher(self): pass
        def open_failed(self, reason): calls.append(reason)
    monkeypatch.setattr(d.telemetry, "for_camera", lambda *a, **k: Tel())
    monkeypatch.setattr(d, "_make_sender", lambda *a: calls.append("outbox") or None)
    monkeypatch.setattr(credstore, "open_store", lambda: MemStore())       # kayıt açılıştan sonra silindi
    cc.add_store_cameras(["giris"])
    try:
        with pytest.raises(SystemExit) as e:
            d._stream_worker_locked("giris", "Giriş", "rtsp://10.0.0.5:554/s", threading.Event())
    finally:
        cc.publish_store_cameras([])
    assert e.value.code == 2 and calls == ["credential_unavailable"]


def test_camera_lock_identity_same_for_embedded_and_sanitized_source():
    old = f"rtsp://admin-kam:{ENC}@10.0.0.5:554/s?channel=1"
    clean = cc.split_embedded(old)[0]
    assert camlock.keys("giris", old, "http://d:8000") == camlock.keys("giris", clean, "http://d:8000")
    assert camlock.source_identity(old) == camlock.source_identity(clean) and PW not in camlock.source_identity(old)


def test_credential_status_lists_declared_cameras_and_embedded_count(monkeypatch):
    s = MemStore()
    s.put("giris", "admin-kam", PW)
    monkeypatch.setenv("CAMERA_CREDENTIAL_SOURCE", "store")
    monkeypatch.setenv("STORE_CREDENTIAL_CAMERAS", "giris")
    monkeypatch.setenv("VIDEO_SOURCES", "[giris]G=rtsp://10.0.0.5/s,[eski]E=rtsp://admin-kam:x1@10.0.0.9/s")
    r = Rec()
    assert credops.credential_status(io=r.io(), store=s) == 0
    assert "[giris] depo: var" in r.text and "STORE_CREDENTIAL_CAMERAS" in r.text and "1 kaynağın adresinde" in r.text
    no_secret(r.text)
    assert "x1" not in r.text


# ================================================================ gerçek OpenCV/FFmpeg + sahte RTSP sunucusu
class FakeRtsp:
    """127.0.0.1'de Basic kimlik doğrulama isteyen sahte RTSP sunucusu: istemcinin gönderdiği 'kullanıcı:parola'."""

    def __init__(self):
        self.got, self.sock = [], socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c):
        buf = b""
        try:
            c.settimeout(10)
            while True:
                d = c.recv(4096)
                if not d:
                    return
                buf += d
                while b"\r\n\r\n" in buf:
                    req, buf = buf.split(b"\r\n\r\n", 1)
                    lines = req.decode("latin-1").split("\r\n")
                    cseq = next((ln.split(":", 1)[1].strip() for ln in lines if ln.lower().startswith("cseq")), "1")
                    auth = next((ln.split(":", 1)[1].strip() for ln in lines if ln.lower().startswith("authorization")),
                                None)
                    if auth and auth.lower().startswith("basic "):
                        self.got.append(base64.b64decode(auth[6:]).decode("utf-8", "replace"))
                        c.sendall(f"RTSP/1.0 404 Not Found\r\nCSeq: {cseq}\r\n\r\n".encode())
                        return
                    c.sendall(f"RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\nWWW-Authenticate: Basic "
                              f"realm=\"sahte\"\r\n\r\n".encode())
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self.sock.close()


@pytest.mark.skipif(importlib.util.find_spec("cv2") is None, reason="OpenCV yok")
def test_real_opencv_sends_identical_credentials_for_original_and_store_built_url():
    """Kanıt: adrese gömülü (yüzde kodlu veya kodsuz) bilgi ile depodan worker_source'un kurduğu adres kameraya AYNI
    kimlik bilgisini gönderir; başarısız bağlantıda stderr/stdout parola veya kullanıcı bilgisi içermez."""
    srv = FakeRtsp()
    child = "import sys, cv2; cap = cv2.VideoCapture(sys.argv[1], cv2.CAP_FFMPEG); print('opened', cap.isOpened())"
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPENCV")}
    env.update(OPENCV_FFMPEG_CAPTURE_OPTIONS="rtsp_transport;tcp", OPENCV_LOG_LEVEL="ERROR",
               OPENCV_FFMPEG_LOGLEVEL="-8")
    try:
        for user, pw, raw_ui in (("op@kam", PW, f"{quote('op@kam', safe='')}:{ENC}"), ("op-kam", PW2, f"op-kam:{PW2}")):
            original = f"rtsp://{raw_ui}@127.0.0.1:{srv.port}/sahte"
            clean, u, p = cc.split_embedded(original)
            assert (u, p) == (user, pw)
            s = MemStore()
            s.put("kam", u, p)
            cc.publish_store_cameras(["kam"])
            try:
                built = cc.worker_source("kam", clean, store=s)
            finally:
                cc.publish_store_cameras([])
            sent = []
            for url in (original, built):
                n = len(srv.got)
                r = subprocess.run([sys.executable, "-c", child, url], capture_output=True, text=True, env=env,
                                   timeout=120)
                assert len(srv.got) == n + 1, r.stdout + r.stderr
                sent.append(srv.got[-1])
                for secret in (pw, quote(pw, safe=""), raw_ui):
                    assert secret not in r.stdout + r.stderr
            assert sent[0] == sent[1] == f"{user}:{pw}"
    finally:
        srv.close()


# ================================================================ gerçek Windows deposu + gerçek komut satırı
@WIN
def test_real_cli_end_to_end_migrate_then_sanitize_then_store_mode(tmp_path):
    win = credstore.open_store()
    assert win.prefix.startswith("PPE-Detector-TEST-")
    det = Path(cc.__file__).parent
    p = write_env(tmp_path, env_text("CAMERA_CREDENTIAL_SOURCE=store\n"))
    penv = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

    def run(*args, inp=None):
        r = subprocess.run([sys.executable, str(det / "camconfig.py"), *args, "--env-file", str(p)], input=inp,
                           capture_output=True, text=True, encoding="utf-8", env=penv, cwd=det, timeout=120)
        no_secret(r.stdout, r.stderr)
        return r
    try:
        r = run("migrate-credentials")
        assert r.returncode == 1 and "id_unconfirmed" not in r.stdout and "--confirm-id" in r.stdout
        r = run("migrate-credentials", "--apply", "--confirm-id", "cam3", inp="TAŞI\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert win.get("giris") == ("admin-kam", PW) and win.get("cam3") == ("op-kam", PW2)
        r = run("clean-env-credentials", "--apply", "--confirm-id", "cam3", inp="SİL\n")
        assert r.returncode == 0, r.stdout[-600:]
        new = p.read_text(encoding="utf-8")
        no_secret(new)
        env = credops._source_env(new)
        ents = protocol.camera_entries(cc.env_source_items(env))[0]
        assert cc.legacy_store_cameras(ents, env, win) == ["giris", "cam3"]
        cc.publish_store_cameras(["giris", "cam3"])
        try:
            assert cc.worker_source("cam3", ents[2][2], store=win) == f"rtsp://op-kam:{quote(PW2, safe='')}@[fd00::7]:8554/live"
        finally:
            cc.publish_store_cameras([])
    finally:
        for cid in win.list_ids():
            win.delete(cid)
