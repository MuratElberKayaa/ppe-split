"""Gerçek PostgreSQL test altyapısı. Yalnızca adı '_test' ile biten TEST_DATABASE_URL veritabanı kullanılır;
oturum başında sıfırdan oluşturulur, Alembic ile head'e getirilir, sonunda silinir. Ana DB'ye dokunulmaz.

FAZ 5: uygulama (api fixture) üretimdeki gibi SINIRLI rolle bağlanır: ppe_app_test (SELECT/INSERT/UPDATE).
Test rolleri kümede geçicidir (adları '_test' ile biter) ve oturum sonunda silinir; üretim rolleri kullanılmaz.
Tablo hazırlığı/temizliği (TRUNCATE) süper kullanıcı engine'iyle yapılır."""
import os
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parent.parent
TEST_URL = os.getenv("TEST_DATABASE_URL", "")     # kullanılmadan önce tests/db_guard.py ile doğrulanır
# FAZ 06-B: arka plan sağlık izleyicisi testlerde kapalı (gerçek saatle yarışmasın); testler app._track_once ile besler.
# UI fixture'ları (tests.ui.*) bu modülü içe aktarır: izleyiciyi isteyen fixture HEALTH_TRACK_SEC'i açıkça verir.
os.environ.setdefault("HEALTH_TRACK_SEC", "0")
APP_ROLE, MIGRATOR_ROLE = "ppe_app_test", "ppe_migrator_test"
ROLE_PASSWORDS = {APP_ROLE: secrets.token_urlsafe(24), MIGRATOR_ROLE: secrets.token_urlsafe(24)}


def _test_db_name() -> str:
    """FAZ 01: DROP/CREATE DATABASE ve rol işlemlerinden ÖNCE hedef doğrulanır (tests/db_guard.py; FAIL-CLOSED).
    Yalnız `cluster_name=ppe-ephemeral-test` ile başlatılmış, test dışı veritabanı içermeyen geçici küme kabul edilir."""
    from tests.db_guard import UnsafeTestTarget, assert_safe_test_target
    if not TEST_URL:
        pytest.exit("TEST_DATABASE_URL tanımlı değil (python tools/reliability/isolated_dashboard_tests.py).", 2)
    try:
        u = assert_safe_test_target(TEST_URL)
    except UnsafeTestTarget as exc:
        pytest.exit(f"Güvenlik (FAIL-CLOSED): test hedefi reddedildi — {exc}. Hiçbir veritabanı işlemi yapılmadı.", 2)
    return u.database


def alembic_cfg(url: str = TEST_URL) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["url"] = url
    cfg.attributes["configure_logger"] = False
    return cfg


_GUARDED: list = []


def _admin_exec(sql: str):
    """Süper kullanıcı komutu (DROP/CREATE DATABASE, DROP ROLE): hedef bu süreçte doğrulanmadıysa önce doğrulanır."""
    if not _GUARDED:
        _GUARDED.append(_test_db_name())
    eng = create_engine(make_url(TEST_URL).set(database="postgres"), isolation_level="AUTOCOMMIT")
    with eng.connect() as c:
        c.execute(text(sql))
    eng.dispose()


def url_for(database: str | None = None, role: str | None = None) -> str:
    """TEST_URL'den türetilmiş adres (başka test veritabanı ve/veya test rolü)."""
    u = make_url(TEST_URL)
    if database:
        u = u.set(database=database)
    if role:
        u = u.set(username=role, password=ROLE_PASSWORDS[role])
    return u.render_as_string(hide_password=False)


def psycopg_conn(url: str) -> psycopg.Connection:
    return psycopg.connect(url.replace("postgresql+psycopg://", "postgresql://", 1))


def setup_test_roles(database: str | None = None):
    from db import roles
    with psycopg_conn(url_for(database)) as c:
        roles.setup(c, app=APP_ROLE, migrator=MIGRATOR_ROLE, app_password=ROLE_PASSWORDS[APP_ROLE],
                    migrator_password=ROLE_PASSWORDS[MIGRATOR_ROLE])


def regrant_app(database: str | None = None):
    """Süper kullanıcıyla yeniden oluşturulmuş tablolar (migration testleri) için uygulama yetkileri."""
    from db import roles
    with psycopg_conn(url_for(database)) as c:
        roles.grants(c, app=APP_ROLE)


@pytest.fixture(scope="session")
def db_url():
    name = _test_db_name()                        # FAIL-CLOSED: güvenli değilse pytest burada durur
    _GUARDED.append(name)
    _admin_exec(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    _admin_exec(f'CREATE DATABASE "{name}"')
    command.upgrade(alembic_cfg(), "head")
    setup_test_roles()
    yield TEST_URL
    from db.session import _engine_for
    _engine_for.cache_clear()                     # önbellekteki engine'ler bırakılır; DROP ... WITH (FORCE) bağlantıları kapatır
    _admin_exec(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    for role in (APP_ROLE, MIGRATOR_ROLE):        # roller yalnızca test veritabanlarında nesne/yetki taşır
        _admin_exec(f'DROP ROLE IF EXISTS "{role}"')


@pytest.fixture(scope="session")
def engine(db_url):
    eng = create_engine(db_url)
    yield eng
    eng.dispose()


@pytest.fixture
def conn(engine):
    """Her test kendi transaction'ında çalışır ve sonunda geri alınır."""
    with engine.connect() as c:
        tx = c.begin()
        yield c
        tx.rollback()


ALL_TABLES = ("camera_configs, incident_review_history, incident_reviews, violation_events, incidents, person_run_reports, "
              "detector_runs, cameras, user_sessions, audit_log, app_users")
ORIGIN = {"Origin": "http://testserver"}
TEST_PASSWORD = "Test-Parola-2026!x"


def make_user(username: str, role: str, cameras=None, password: str = TEST_PASSWORD) -> int:
    """Uygulama rolüyle (DATABASE_URL) kullanıcı oluşturur."""
    from auth import store
    from db.session import get_session
    with get_session() as s, s.begin():
        return store.create_user(s, username, password, role, cameras)


def login(client, username: str, password: str = TEST_PASSWORD) -> dict:
    """Oturum açar; çerez istemcide kalır. Döner: /api/auth/login gövdesi (csrf_token dahil)."""
    r = client.post("/api/auth/login", json={"username": username, "password": password}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    assert client.get("/api/auth/me").status_code == 200      # oturum önbelleği ısınır (DB kesintisi testleri)
    return r.json()


def reset_security_state():
    from auth import security
    security.IP_LIMITER.clear()
    with security._CACHE_LOCK:
        security._CACHE.clear()
    with security._AUDIT_LOCK:
        security._AUDIT_SEEN.clear()


@pytest.fixture
def api(db_url, engine, monkeypatch):
    """Uygulama ppe_test'e bağlı; her test boş DB, boş RAM ve boş test snapshot klasörüyle başlar.
    FAZ 6: istemci 'test_admin' (admin, tüm kameralar) olarak oturum açmıştır; X-CSRF-Token başlığı hazırdır."""
    import app as app_module
    from fastapi.testclient import TestClient
    regrant_app()
    monkeypatch.setenv("DATABASE_URL", url_for(role=APP_ROLE))      # uygulama sınırlı rolle çalışır
    with engine.begin() as c:
        c.execute(text(f"TRUNCATE {ALL_TABLES} RESTART IDENTITY"))
    with app_module.LOCK:
        app_module.CAMS.clear()
        app_module.ALERTS.clear()
        app_module.ALERT_SEQ = 0
    app_module.flush_heartbeats()
    app_module._HB.clear()
    app_module._HB_PENDING.clear()
    reset_security_state()
    for f in app_module.SNAP_DIR.iterdir():
        f.unlink()
    client = TestClient(app_module.app)
    make_user("test_admin", "admin")
    login(client, "test_admin")
    yield client
    app_module.flush_heartbeats()                 # arka plan canlılık yazımı TRUNCATE ile yarışmasın
    with engine.begin() as c:                     # sonraki (şema/migration) testlerine veri taşınmasın
        c.execute(text(f"TRUNCATE {ALL_TABLES} RESTART IDENTITY"))
    reset_security_state()


@pytest.fixture
def anon(api):
    """Oturumsuz istemci (aynı temiz DB/RAM durumu; api fixture'ı veriyi hazırlar)."""
    import app as app_module
    from fastapi.testclient import TestClient
    return TestClient(app_module.app)


def count(engine, table: str, where: str = "", **params) -> int:
    with engine.connect() as c:
        return c.execute(text(f"SELECT count(*) FROM {table} {where}"), params).scalar()


# ---------------------------------------------------------------- yardımcılar
UNIQUE, FK, CHECK, NOT_NULL = "23505", "23503", "23514", "23502"


def violates(conn, sql: str, params: dict, sqlstate: str):
    """Komutun belirtilen SQLSTATE ile reddedildiğini doğrular (savepoint ile; dış transaction bozulmaz)."""
    with pytest.raises(IntegrityError) as ei:
        with conn.begin_nested():
            conn.execute(text(sql), params)
    assert ei.value.orig.sqlstate == sqlstate, f"beklenen {sqlstate}, gelen {ei.value.orig.sqlstate}: {ei.value.orig}"


def seed(conn) -> dict:
    """cam1/cam2 kameraları ve her birine bir run."""
    ids = {"r1": uuid.uuid4(), "r2": uuid.uuid4()}
    conn.execute(text("INSERT INTO cameras (id, name, source_kind) VALUES ('cam1', 'Giriş', 'file'), ('cam2', 'Kule', 'rtsp')"))
    conn.execute(text("INSERT INTO detector_runs (id, camera_id, loop_no) VALUES (:r1, 'cam1', 1), (:r2, 'cam2', 1)"), ids)
    return ids


# 0002'den beri her olayın incidents satırı olmalı; aynı ifadede (CTE) eklenir.
INCIDENT_CTE = """WITH inc AS (INSERT INTO incidents (id, run_id, camera_id, pid)
    VALUES (:incident_id, :run_id, :camera_id, :pid) ON CONFLICT (id) DO NOTHING) """
EVENT_INSERT = """INSERT INTO violation_events (event_id, incident_id, run_id, camera_id, pid, event_type,
    missing_helmet, missing_vest, missing_text, helmet_rate, vest_rate, video_time_sec, occurred_at, box, snapshot_path)
    VALUES (:event_id, :incident_id, :run_id, :camera_id, :pid, :event_type, :missing_helmet, :missing_vest,
    :missing_text, :helmet_rate, :vest_rate, :video_time_sec, :occurred_at, CAST(:box AS jsonb), :snapshot_path)"""
EVENT_SQL = INCIDENT_CTE + EVENT_INSERT


def event(run_id, **over) -> dict:
    ev = {"event_id": uuid.uuid4(), "incident_id": uuid.uuid4(), "run_id": run_id, "camera_id": "cam1", "pid": 7,
          "event_type": "start", "missing_helmet": True, "missing_vest": False, "missing_text": "Baretsiz",
          "helmet_rate": 12, "vest_rate": 78, "video_time_sec": 12.4,
          "occurred_at": datetime(2026, 10, 28, 11, 29, tzinfo=timezone.utc),
          "box": "[20, 30, 200, 420]", "snapshot_path": None}
    ev.update(over)
    return ev
