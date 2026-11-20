"""FAZ 03: ihlal görüntüsü imhası (maintenance.retention). Varsayılan kapalı; elle imha tam onay ister; otomatik mod
açık ayar + güvenlik sınırı ister; DB kayıtları değişmez; imha kaydı audit_log'da; API imha edilen görüntüyü eksik
dosyadan ayırır. Araç uygulamanın sınırlı rolüyle (DELETE yetkisi yok) çalışır."""
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

import app as app_module
from maintenance import retention
from tests.conftest import count
from tests.helpers import B64_A, event, frame_payload, post_frame

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def ingest(api, at, cam="cam1"):
    run, inc = uuid.uuid4(), uuid.uuid4()
    ev = event("start", run_id=run, incident_id=inc, cam=cam, at=at, snapshot=B64_A)
    assert post_frame(api, frame_payload([ev], cam=cam, run_id=run)).status_code == 200
    return {"inc": str(inc), "event_id": ev["event_id"], "file": app_module.SNAP_DIR / f"alert_{ev['event_id']}.jpg"}


@pytest.fixture
def data(api, monkeypatch):
    for k in ("SNAPSHOT_RETENTION_DAYS", "RETENTION_AUTO", "RETENTION_AUTO_MAX"):
        monkeypatch.delenv(k, raising=False)
    d = {"old": ingest(api, NOW - timedelta(days=40)), "mid": ingest(api, NOW - timedelta(days=10)),
         "new": ingest(api, NOW - timedelta(hours=2))}
    assert all(x["file"].is_file() for x in d.values())
    return d


def files():
    return sorted(p.name for p in app_module.SNAP_DIR.iterdir())


def run(*args):
    return retention.run(list(args), data_dir=app_module.DATA_DIR)


def purges(engine):
    with engine.connect() as c:
        return [dict(r) for r in c.execute(text(
            "SELECT event, outcome, detail FROM audit_log WHERE event = 'retention_purge' ORDER BY id")).mappings()]


def test_disabled_when_no_retention_period(data, engine):
    before = files()
    code, res = run()
    assert code == 0 and res["mode"] == "KAPALI" and "tanımlı değil" in res["note"]
    code, res = run("--apply", "--confirm", "2")
    assert code == 2 and "hiçbir şey silinmedi" in res["error"]
    assert files() == before and purges(engine) == []


@pytest.mark.parametrize("days", ["0", "-5", "abc", "3651", "7.5"])
def test_invalid_period_is_refused(data, monkeypatch, days):
    before = files()
    assert run("--days", days)[0] == 2
    monkeypatch.setenv("SNAPSHOT_RETENTION_DAYS", days)
    assert run()[0] == 2
    with pytest.raises(retention.RetentionError):        # dashboard açılışı da durur (sessizce yok sayılmaz)
        retention.configured_days()
    assert files() == before


def test_dry_run_selects_only_expired_and_changes_nothing(data, engine):
    before = files()
    code, res = run("--days", "30")
    assert code == 0 and res["would_delete"] == 1 and res["mode"].startswith("DRY RUN")
    code, res = run("--days", "7")
    assert code == 0 and res["would_delete"] == 2 and res["bytes"] > 0 and res["already_gone"] == 0
    assert files() == before and purges(engine) == []


def test_apply_requires_exact_confirmation(data, engine):
    before = files()
    for n in ("1", "3", "-1"):
        code, res = run("--days", "7", "--apply", "--confirm", n)
        assert code == 2 and "onay uyuşmuyor" in res["error"]
    assert files() == before and purges(engine) == []


def test_apply_deletes_files_keeps_records_and_writes_destruction_log(data, engine):
    events_before = count(engine, "violation_events")
    code, res = run("--days", "7", "--apply", "--confirm", "2")
    assert code == 0 and res["deleted"] == 2 and res["failed"] == 0 and res["mode"] == "manual"
    assert not data["old"]["file"].exists() and not data["mid"]["file"].exists() and data["new"]["file"].is_file()
    assert count(engine, "violation_events") == events_before                       # olay kaydı silinmez
    assert count(engine, "violation_events", "WHERE snapshot_path IS NOT NULL") == 3  # yol kayıtta kalır
    (log,) = purges(engine)
    d = log["detail"]
    assert log["outcome"] == "success" and d["reason"] == "manual" and d["threshold_days"] == 7 and d["count"] == 2
    assert d["failed"] == 0 and d["bytes"] == res["bytes_freed"] > 0 and d["first_at"] and d["last_at"] and d["cutoff"]
    assert "alert_" not in json.dumps(d)                                           # dosya adı imha kaydına yazılmaz
    code, again = run("--days", "7")                                               # tekrar: aday yok
    assert code == 0 and again["would_delete"] == 0 and again["already_gone"] == 2


def test_app_role_has_no_delete_privilege_but_tool_works(data, engine):
    from db.session import get_session
    with get_session() as s:                                                       # aracın kullandığı rol
        assert s.execute(text("SELECT has_table_privilege(current_user, 'violation_events', 'DELETE')")).scalar() is False
    assert run("--days", "7", "--apply", "--confirm", "2")[1]["deleted"] == 2


def test_one_file_belongs_to_one_event(data, engine):
    """Şema değişmezi: snapshot_path tekildir; bir görüntüyü yalnız tek olay anar (kesim kuralı bunun üzerine)."""
    with engine.connect() as c:
        uniq = c.execute(text("SELECT count(*) FROM pg_indexes WHERE tablename = 'violation_events' "
                              "AND indexdef ILIKE '%UNIQUE%(snapshot_path)%'")).scalar()
    assert uniq == 1


def test_event_changed_between_plan_and_apply_keeps_the_file(data, engine):
    """Silmeden hemen önce aynı kesimle yeniden denetlenir: bu arada kesimin ötesine geçen kayıt korunur."""
    from db.session import get_session
    with get_session() as s, s.begin():
        p = retention.plan(s, app_module.DATA_DIR, 7)
        assert len(p["delete"]) == 2
        with engine.begin() as c:                                                  # başka bağlantı (ör. düzeltme)
            c.execute(text("UPDATE violation_events SET occurred_at = now() WHERE event_id = :e"),
                      {"e": data["mid"]["event_id"]})
        res = retention.apply(s, app_module.DATA_DIR, p, mode="manual")
    assert res["deleted"] == 1 and res["kept_changed"] == 1
    assert data["mid"]["file"].is_file() and not data["old"]["file"].exists()


def test_symlink_and_non_regular_entries_are_not_followed(data, engine):
    outside = app_module.DATA_DIR / "disarida_retention.jpg"
    outside.write_bytes(b"dokunulmaz")
    try:
        data["old"]["file"].unlink()
        data["old"]["file"].symlink_to(outside)                                    # aday adına sembolik bağ
        data["mid"]["file"].unlink()
        data["mid"]["file"].mkdir()                                                # aday adına klasör
        code, res = run("--days", "7")
        assert code == 0 and res["would_delete"] == 0 and res["skipped_unsafe"] == 2
        assert run("--days", "7", "--apply", "--confirm", "0")[1]["deleted"] == 0
        assert outside.read_bytes() == b"dokunulmaz" and data["mid"]["file"].is_dir()
    finally:
        outside.unlink(missing_ok=True)
        if data["old"]["file"].is_symlink():
            data["old"]["file"].unlink()
        if data["mid"]["file"].is_dir():
            data["mid"]["file"].rmdir()


def test_auto_mode_needs_explicit_opt_in_and_respects_cap(data, engine, monkeypatch):
    before = files()
    assert run("--auto") == (0, {"mode": "KAPALI", "note": "RETENTION_AUTO=1 değil; otomatik imha yapılmadı"})
    monkeypatch.setenv("RETENTION_AUTO", "1")
    code, res = run("--auto")
    assert code == 2 and "SNAPSHOT_RETENTION_DAYS tanımlı değil" in res["error"]
    monkeypatch.setenv("SNAPSHOT_RETENTION_DAYS", "7")
    assert run("--auto", "--days", "7")[0] == 2                                    # otomatik modda süre yalnız ortamdan
    monkeypatch.setenv("RETENTION_AUTO_MAX", "1")
    code, res = run("--auto")
    assert code == 2 and "sınır" in res["error"] and "--confirm 2" in res["error"]
    monkeypatch.setenv("RETENTION_AUTO_MAX", "yanlis")
    assert run("--auto")[0] == 2
    assert files() == before and purges(engine) == []
    monkeypatch.setenv("RETENTION_AUTO_MAX", "5")
    code, res = run("--auto")
    assert code == 0 and res["deleted"] == 2 and res["mode"] == "auto"
    assert purges(engine)[0]["detail"]["reason"] == "auto"


def test_api_distinguishes_destroyed_from_missing(data, api, monkeypatch):
    assert run("--days", "7", "--apply", "--confirm", "2")[1]["deleted"] == 2
    data["new"]["file"].unlink()                                                   # beklenmeyen eksik dosya
    monkeypatch.setattr(app_module, "SNAPSHOT_RETENTION_DAYS", 7)
    get = lambda k: api.get(f"/api/history/incidents/{data[k]['inc']}").json()
    old, new = get("old"), get("new")
    assert old["snapshot"] is None and old["snapshot_expired"] is True and old["snapshot_missing"] is False
    assert old["timeline"][0]["snapshot_expired"] is True
    assert new["snapshot_expired"] is False and new["snapshot_missing"] is True
    listed = {i["incident_id"]: i for i in api.get("/api/history/incidents").json()["items"]}
    assert listed[data["mid"]["inc"]]["snapshot_expired"] is True
    monkeypatch.setattr(app_module, "SNAPSHOT_RETENTION_DAYS", None)               # süre tanımlı değilse eski davranış
    old = get("old")
    assert old["snapshot_missing"] is True and old["snapshot_expired"] is False


def test_cli_json_output(data, capsys):
    assert os.environ["DATA_DIR"] and app_module.DATA_DIR.samefile(os.environ["DATA_DIR"])   # CLI aynı klasörü okur
    assert retention.main(["--days", "7", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["would_delete"] == 2 and res["mode"].startswith("DRY RUN")
