"""運用者が指定するデプロイ設定。秘密は環境変数からのみ受け取る。"""
from copy import deepcopy
from dataclasses import dataclass, field
import json
import os
import re
from uuid import UUID

from identity_core import identity_claims, normalize_email
from oauth_registration import RestrictedRegistration


_PROJECT = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
_ACCOUNT = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_REQUIRED = {
    "project_id", "firestore_database", "namespace", "public_origin", "google_client_id",
    "runtime_service_account", "reader_service_account", "scheduler_service_account",
}
_REGISTRATION_SETTINGS = {"registration_templates", "registration_profiles"}
_OPTIONAL = _REGISTRATION_SETTINGS | {"required_recovery_id", "connection_profiles", "mcp_profile", "fixed_profile_user_ids"}


class ConfigurationError(ValueError):
    def __init__(self):
        super().__init__("gateway_configuration_unavailable")


def _validate_connection_profiles(profiles, reserved_accounts):
    keys = {"execution_project", "source_project", "source_dataset", "location", "maximum_bytes_billed",
            "views", "free_account", "fixed_account"}
    accounts = set(reserved_accounts)
    grants = set()
    if not isinstance(profiles, dict) or len(profiles) > 32:
        raise ConfigurationError()
    for name, row in profiles.items():
        if not re.fullmatch("[a-z][a-z0-9_-]{0,62}", name) or set(row) != keys:
            raise ConfigurationError()
        for key in ("source_project", "execution_project"):
            if not re.fullmatch(_PROJECT, row[key]):
                raise ConfigurationError()
        if (not re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,127}", row["source_dataset"])
                or not re.fullmatch("[a-zA-Z][a-zA-Z0-9-]{1,31}", row["location"])
                or type(row["maximum_bytes_billed"]) is not int or not 1 <= row["maximum_bytes_billed"] <= 2**53-1
                or type(row["views"]) is not list or not 1 <= len(row["views"]) <= 100):
            raise ConfigurationError()
        for view in row["views"]:
            grant = (row["source_project"], row["source_dataset"], view)
            if grant in grants:
                raise ConfigurationError()
            grants.add(grant)
            if not re.fullmatch(rf"{_PROJECT}\.[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*", view):
                raise ConfigurationError()
        for key in ("free_account", "fixed_account"):
            account = row[key]
            if account in accounts or not re.fullmatch(rf"{_ACCOUNT}@{_PROJECT}\.iam\.gserviceaccount\.com", account):
                raise ConfigurationError()
            accounts.add(account)


@dataclass(frozen=True)
class GatewaySettings:
    project_id: str
    firestore_database: str
    namespace: str
    public_origin: str
    google_client_id: str
    runtime_service_account: str
    reader_service_account: str
    scheduler_service_account: str
    google_client_secret: str = field(repr=False)
    bootstrap_email: str = field(repr=False)
    bootstrap_sub: str = field(repr=False)
    registration_templates: tuple = field(default=(), repr=False)
    registration_profiles: tuple = field(default=(), repr=False)
    required_recovery_id: str | None = None
    mcp_profile: str = "legacy"
    fixed_profile_user_ids: tuple | None = None
    connection_profiles: dict = field(default_factory=dict)

    def __post_init__(self):
        self.validate()

    def validate(self):
        valid = False
        try:
            host = self.public_origin.removeprefix("https://")
            origin_valid = (
                self.public_origin == "https://" + host
                and len(host) <= 253
                and re.fullmatch(rf"(?:{_HOST_LABEL}\.)+[a-z][a-z0-9-]{{0,62}}", host)
                and not host.endswith(".localhost")
            )
            accounts = (self.runtime_service_account, self.reader_service_account, self.scheduler_service_account)
            if not (
                re.fullmatch(_PROJECT, self.project_id)
                and re.fullmatch(r"\(default\)|[a-z][a-z0-9-]{2,61}[a-z0-9]", self.firestore_database)
                and str(UUID(self.namespace)) == self.namespace
                and (self.required_recovery_id is None or str(UUID(self.required_recovery_id)) == self.required_recovery_id)
                and self.mcp_profile in ("fixed", "legacy")
                and origin_valid
                and re.fullmatch(r"[a-zA-Z0-9_-]+\.apps\.googleusercontent\.com", self.google_client_id)
                and len(set(accounts)) == 3
                and all(re.fullmatch(rf"{_ACCOUNT}@{re.escape(self.project_id)}\.iam\.gserviceaccount\.com", account)
                        for account in accounts)
                and isinstance(self.google_client_secret, str) and self.google_client_secret
                and normalize_email(self.bootstrap_email) == self.bootstrap_email
                and re.fullmatch(r"[!-~]{1,255}", self.bootstrap_sub)
                and type(self.registration_templates) is tuple
                and type(self.registration_profiles) is tuple
            ):
                raise ConfigurationError()
            users = self.fixed_profile_user_ids
            if users is not None and (
                type(users) is not tuple or len(users) != len(set(users))
                or not all(isinstance(uid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,150}", uid) for uid in users)
            ):
                raise ConfigurationError()
            _validate_connection_profiles(self.connection_profiles, accounts)
            RestrictedRegistration(None, self.registration_templates, profiles=self.registration_profiles)
            valid = True
        except Exception:
            pass
        if not valid:
            raise ConfigurationError()

    @classmethod
    def from_dict(cls, config, *, environ=None):
        try:
            if type(config) is not dict or not _REQUIRED <= config.keys() <= _REQUIRED | _OPTIONAL:
                raise ConfigurationError()
            data = deepcopy(config)
            if "fixed_profile_user_ids" in data:
                if type(data["fixed_profile_user_ids"]) is not list:
                    raise ConfigurationError()
                data["fixed_profile_user_ids"] = tuple(data["fixed_profile_user_ids"])
            for key in _REGISTRATION_SETTINGS:
                value = data.get(key, [])
                if type(value) is not list:
                    raise ConfigurationError()
                data[key] = tuple(value)
            env = os.environ if environ is None else environ
            if "BOOTSTRAP_ADMIN_IDENTITY" in env:
                claims = json.loads(env["BOOTSTRAP_ADMIN_IDENTITY"])
                if type(claims) is not dict or set(claims) != {"iss", "sub", "email", "email_verified"}:
                    raise ConfigurationError()
                email, _ = identity_claims(claims)
                subject = claims["sub"]
            else:
                email = normalize_email(env["BOOTSTRAP_ADMIN_EMAIL"])
                subject = env["BOOTSTRAP_ADMIN_GOOGLE_SUB"]
            return cls(
                **data,
                google_client_secret=env["GA4_BRIDGE_GOOGLE_CLIENT_SECRET"],
                bootstrap_email=email,
                bootstrap_sub=subject,
            )
        except Exception:
            pass
        raise ConfigurationError()
