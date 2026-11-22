"""Add tenant-scoped external identity bindings and audit history."""

from alembic import op
import sqlalchemy as sa

revision = "f5a7c9e1b304"
down_revision = "f2c4e6a8b013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "external_identity_bindings",
        sa.Column("workspace_id", sa.String(160), nullable=False),
        sa.Column("issuer", sa.String(500), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_by_user_id", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_by_user_id", sa.BigInteger(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["workspace_id", "user_id"],
            [
                "workspace_memberships.workspace_id",
                "workspace_memberships.user_id",
            ],
            name="fk_external_identity_membership",
        ),
        sa.PrimaryKeyConstraint(
            "workspace_id", "issuer", "subject",
            name="pk_external_identity_bindings",
        ),
    )
    op.create_index(
        "uq_external_identity_user_active",
        "external_identity_bindings",
        ["workspace_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("active = true"),
        sqlite_where=sa.text("active = 1"),
    )
    op.create_table(
        "external_identity_binding_audit",
        sa.Column("audit_id", sa.String(160), nullable=False),
        sa.Column("workspace_id", sa.String(160), nullable=False),
        sa.Column("issuer", sa.String(500), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("actor_user_id", sa.BigInteger(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("old_state_json", sa.Text(), nullable=True),
        sa.Column("new_state_json", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint(
            "audit_id", name="pk_external_identity_binding_audit"
        ),
    )


def downgrade() -> None:
    op.drop_table("external_identity_binding_audit")
    op.drop_index(
        "uq_external_identity_user_active",
        table_name="external_identity_bindings",
    )
    op.drop_table("external_identity_bindings")
