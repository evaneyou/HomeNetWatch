from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_SECRET_KEY = "dev-secret-change-me-in-production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://hns:hns-dev-password@127.0.0.1:55432/hns"
    # Postgres limits for every connection the server opens, in milliseconds (0 turns one off). With none, one
    # stuck query or lock wait holds its pooled connection for as long as it lasts, and requests that queue behind
    # it use up the whole pool (2026-12-13: 15 of 15 for 11 minutes). Generous enough for the KPI and retention jobs.
    db_statement_timeout_ms: int = 300_000
    db_lock_timeout_ms: int = 30_000
    db_idle_in_transaction_timeout_ms: int = 600_000
    secret_key: str = DEFAULT_SECRET_KEY
    # While rotating SECRET_KEY, the old value: what it signed and encrypted is still accepted (see app/keys.py).
    secret_key_previous: str = ""
    cors_origins: str = "http://127.0.0.1:3847,http://localhost:3847"
    cookie_secure: bool = False
    cookie_samesite: str = "lax"
    session_cookie_name: str = "hns_session"
    session_max_age: int = 60 * 60 * 24 * 7
    guest_idle_seconds: int = 180
    # DB-IP City Lite file used to place guest visitors (see scripts/update-geoip.sh). Empty or missing: no places.
    geoip_db: str = "/geoip/dbip-city-lite.mmdb"

    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: str = "admin-change-me"
    bootstrap_viewer_username: str = "viewer"
    bootstrap_viewer_password: str = "viewer-change-me"
    bootstrap_guest_username: str = "guest"
    bootstrap_guest_password: str = "guest"
    wireguard_endpoint: str = "192.0.2.10:51820"
    wireguard_state_dir: str = ""
    # Remote agents pin this key, so check-in and poll only answer over HTTPS.
    agent_require_https: bool = True
    # The agent API port (8848) is public so agents at home can enroll. It serves only /api/v1/agents/*.
    agent_api_only: bool = False
    # /docs and /openapi.json list every route and schema. Off unless a developer turns them on (API_DOCS=1).
    api_docs: bool = False
    # Only these peers may say who the client is in X-Forwarded-For: host names (resolved) or addresses.
    # In production that is the Caddy container. A request from anyone else is keyed by its own address.
    trusted_proxies: str = "caddy"
    tls_dir: str = "/var/lib/hns-tls"
    rtnp_state_dir: str = ""
    rtnp_udp_port: int = 8998
    rtnp_control_port: int = 8999
    gemini_api_key: str = ""
    # Email for the admin: a sign-in code after the password, and a password reset link (see app/mailer.py).
    # All three must be set for either to work. RESEND_API_KEY is a secret; EMAIL_FROM must be on a domain
    # verified in Resend; ADMIN_EMAIL is the mailbox of the bootstrap admin account.
    resend_api_key: str = ""
    email_from: str = ""
    admin_email: str = ""
    # The dashboard's public address, such as https://hns.example.com. Reset links are built from it and never
    # from the request's Host header, which the sender of a request controls. Empty: no reset links are sent.
    public_url: str = ""

    @model_validator(mode="after")
    def _no_default_secret_in_production(self) -> "Settings":
        # COOKIE_SECURE=true is the production setting (see docs/deploy.md).
        if self.cookie_secure and self.secret_key == DEFAULT_SECRET_KEY:
            raise ValueError("SECRET_KEY is still the development default. Set a long random value in .env.")
        return self

    @property
    def trusted_proxy_list(self) -> list[str]:
        return [item.strip() for item in self.trusted_proxies.split(",") if item.strip()]

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
