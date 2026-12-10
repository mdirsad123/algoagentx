"""Funded V1 Phase 6: funded profile versioning, template lineage and metadata.

Adds to funded_account_profiles (existing ids and every FK to them are unchanged):
  version                  current editable version (existing rows start at 1)
  source_template_id       template a private copy was duplicated from (SET NULL)
  source_template_version  template version at duplication time
  metadata_json            informational metadata (purchase date, add-ons) + user risk defaults
Creates funded_account_profile_versions: one immutable full-rule snapshot per (profile, version).
Existing profiles get their version-1 history row lazily, before their first edit.

Additive only. Not applied to any persistent database by this change.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20270105_funded_profile_versions"
down_revision = "20270104_funded_copy_trading"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("funded_account_profiles", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("funded_account_profiles", sa.Column(
        "source_template_id", UUID(as_uuid=True),
        sa.ForeignKey("funded_account_profiles.id", ondelete="SET NULL", name="fk_funded_profiles_source_template"),
        nullable=True))
    op.add_column("funded_account_profiles", sa.Column("source_template_version", sa.Integer(), nullable=True))
    op.add_column("funded_account_profiles", sa.Column("metadata_json", JSONB(), nullable=True))
    op.create_index("ix_funded_account_profiles_source_template_id", "funded_account_profiles", ["source_template_id"])
    op.create_table(
        "funded_account_profile_versions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("profile_id", UUID(as_uuid=True), sa.ForeignKey("funded_account_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("snapshot", JSONB(), nullable=False),
        sa.Column("rule_status", sa.String(30), nullable=False),
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("profile_id", "version", name="uq_funded_profile_versions_profile_version"),
        sa.CheckConstraint("version >= 1", name="ck_funded_profile_versions_version"),
        sa.CheckConstraint("rule_status IN ('COMPLETE', 'RULES_INCOMPLETE')", name="ck_funded_profile_versions_rule_status"),
    )


def downgrade():
    op.drop_table("funded_account_profile_versions")
    op.drop_index("ix_funded_account_profiles_source_template_id", table_name="funded_account_profiles")
    op.drop_column("funded_account_profiles", "metadata_json")
    op.drop_column("funded_account_profiles", "source_template_version")
    op.drop_column("funded_account_profiles", "source_template_id")
    op.drop_column("funded_account_profiles", "version")
