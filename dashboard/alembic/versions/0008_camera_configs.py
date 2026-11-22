"""Dashboard'da yönetilen kamera yapılandırması (eklemeli; 0001-0007 değişmez, mevcut tablolarda hiçbir satır değişmez)

camera_configs: kamera başına (cameras.id) İSTENEN yapılandırma. Neden ayrı tablo:
- cameras.name dedektörden gelen her olay/canlılık kaydıyla güncellenir (gözlem); yönetilen ad orada ezilirdi.
- Kayıtlı (istenen) yapılandırma ile dedektörde UYGULANAN ayrıdır: config_version (dedektörü ilgilendiren her değişiklikte
  +1), sync_* (dedektör bilgisayarındaki camconfig.py sync sonucu), uygulanan sürüm ise karelerle bildirilir (DB'de değil).
- revision: iyimser kilit (her değişiklikte +1; eşzamanlı düzenleme 409).
Kimlik bilgisi (kullanıcı/parola) bu tabloda YOKTUR ve tutulamaz: yalnız şema/host/port/yol (kimlik bilgisiz). Parola
dedektör bilgisayarında kalır (detector/.env CAMERA_CRED_<kimlik>). Satır silinmez (ppe_app'te DELETE yok); pasifleştirme
desired_enabled=false'tur ve geçmiş olay/snapshot/kamera yetkilerine dokunmaz.

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-22 18:00:00+00:00
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0008"
down_revision: Union[str, None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CHECKS = {
    "display_name_format": "char_length(display_name) BETWEEN 1 AND 120 AND display_name !~ '[]=[]' AND display_name !~ '[[:cntrl:]]'",
    "site_format": "site IS NULL OR (char_length(site) BETWEEN 1 AND 120 AND site !~ '[[:cntrl:]]')",
    "scheme": "source_scheme IN ('rtsp', 'rtsps')",
    "host_format": "source_host ~ '^[A-Za-z0-9.:-]{1,253}$'",
    "port_range": "source_port BETWEEN 1 AND 65535",
    "path_format": "char_length(source_path) <= 512 AND source_path ~ '^/[^[:space:]@]*$'",
    "versions_positive": "config_version >= 1 AND revision >= 1",
    "sync_result": "sync_result IS NULL OR sync_result IN ('staged', 'failed')",
    "sync_consistent": "(sync_result IS NULL) = (sync_version IS NULL)",
    "sync_reason_format": "sync_reason IS NULL OR sync_reason ~ '^[a-z0-9_]{1,40}$'",
    "test_result_format": "test_result IS NULL OR test_result ~ '^[a-z0-9_]{1,40}$'",
}


def upgrade() -> None:
    op.create_table(
        "camera_configs",
        sa.Column("camera_id", sa.String(length=40), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("site", sa.String(length=120), nullable=True),
        sa.Column("source_scheme", sa.String(length=8), nullable=False),
        sa.Column("source_host", sa.String(length=253), nullable=False),
        sa.Column("source_port", sa.Integer(), nullable=False),
        sa.Column("source_path", sa.String(length=512), nullable=False),
        sa.Column("credential_required", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("desired_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("config_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("revision", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("sync_version", sa.Integer(), nullable=True),
        sa.Column("sync_result", sa.String(length=16), nullable=True),
        sa.Column("sync_reason", sa.String(length=40), nullable=True),
        sa.Column("sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("test_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("test_result", sa.String(length=40), nullable=True),
        *[sa.CheckConstraint(sql, name=op.f(f"ck_camera_configs_{name}")) for name, sql in CHECKS.items()],
        sa.ForeignKeyConstraint(["camera_id"], ["cameras.id"], name=op.f("fk_camera_configs_camera_id_cameras"),
                                ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["updated_by"], ["app_users.id"], name=op.f("fk_camera_configs_updated_by_app_users"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("camera_id", name=op.f("pk_camera_configs")),
        sa.UniqueConstraint("source_scheme", "source_host", "source_port", "source_path",
                            name=op.f("uq_camera_configs_source")),
    )


def downgrade() -> None:
    if context.get_x_argument(as_dictionary=True).get("allow_data_loss") != "1":
        if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM camera_configs)")).scalar():
            raise RuntimeError("Downgrade durduruldu: yönetilen kamera yapılandırması var. "
                               "Bilerek silmek için: alembic -x allow_data_loss=1 downgrade 0007")
    op.drop_table("camera_configs")
