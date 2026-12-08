"""Authentication hardening: session versions, OTP resend cap, email verification tokens.

Additive and idempotent:
  * users.session_version (int, default 0) - bumped to revoke all sessions of a user.
  * admin_login_otps.resend_count (int, default 0) - per-session resend cap.
  * email_verification_tokens - single-use, hashed verification links.
  * admin_login_otps / password_reset_tokens are created when an environment never had
    them (they were previously created outside Alembic).

Existing users keep email_verified as stored. Local accounts that never verified must
verify their email before their next password login (a verification link is offered on
the login page). Every existing session is invalidated by the new token format.
"""
from alembic import op

revision = "20261210_auth_session_hardening"
down_revision = "20261208_feature_access_global_modes"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS session_version integer NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified boolean NOT NULL DEFAULT false")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_login_otps (
            id uuid PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            email varchar NOT NULL,
            otp_hash varchar(128) NOT NULL,
            purpose varchar(50) NOT NULL DEFAULT 'ADMIN_LOGIN',
            attempts integer NOT NULL DEFAULT 0,
            max_attempts integer NOT NULL DEFAULT 5,
            expires_at timestamptz NOT NULL,
            used_at timestamptz,
            resend_count integer NOT NULL DEFAULT 0,
            resend_available_at timestamptz,
            last_sent_at timestamptz,
            ip_address text,
            user_agent text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("ALTER TABLE admin_login_otps ADD COLUMN IF NOT EXISTS resend_count integer NOT NULL DEFAULT 0")
    op.execute("CREATE INDEX IF NOT EXISTS ix_admin_login_otps_user_created ON admin_login_otps (user_id, created_at)")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS password_reset_tokens (
            id uuid PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash text NOT NULL,
            expires_at timestamptz NOT NULL,
            used_at timestamptz,
            created_at timestamptz DEFAULT now(),
            request_ip text,
            user_agent text
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_password_reset_tokens_user_created ON password_reset_tokens (user_id, created_at)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_password_reset_tokens_token_hash ON password_reset_tokens (token_hash)")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS email_verification_tokens (
            id uuid PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            email text NOT NULL,
            token_hash text NOT NULL UNIQUE,
            expires_at timestamptz NOT NULL,
            used_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            request_ip text
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_email_verification_tokens_user_id ON email_verification_tokens (user_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_email_verification_tokens_expires_at ON email_verification_tokens (expires_at)")


def downgrade():
    op.execute("DROP TABLE IF EXISTS email_verification_tokens")
    op.execute("ALTER TABLE admin_login_otps DROP COLUMN IF EXISTS resend_count")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS session_version")
