"""導入済みの公開client templateだけを許可する、件数が有界のDCR。"""
import json

from oauth_core import OAuthError, token_hash
from oauth_policy import redirect_matches, valid_redirect
from registration_profiles import register_profile, validate_profiles

class RestrictedRegistration:
    def __init__(self, core, templates, *, profiles=()):
        self.profiles = validate_profiles(profiles)
        if len(templates) + len(self.profiles) > 8: raise ValueError("Too many client templates")
        self.core, self.templates = core, templates
        keys = {"client_name", "redirect_uris", "token_endpoint_auth_method"}
        for template in templates:
            if type(template) is not dict or template.keys() != keys:
                raise ValueError("Invalid registration template fields")
            name, redirects = template["client_name"], template["redirect_uris"]
            if (template["token_endpoint_auth_method"] != "none"
                    or not isinstance(name, str) or not name.strip() or len(name) > 100
                    or type(redirects) is not list or not 1 <= len(redirects) <= 8
                    or not all(valid_redirect(uri) for uri in redirects)
                    or len(set(redirects)) != len(redirects)):
                raise ValueError("Only explicit public client templates are supported")

    def register(self, metadata):
        for profile in self.profiles:
            response = register_profile(self.core, profile, metadata)
            if response is not None: return response
        allowed = {"client_name", "redirect_uris", "token_endpoint_auth_method", "grant_types", "response_types"}
        if (not isinstance(metadata, dict) or set(metadata) - allowed
                or metadata.get("token_endpoint_auth_method", "none") != "none"
                or metadata.get("grant_types", ["authorization_code", "refresh_token"]) != ["authorization_code", "refresh_token"]
                or metadata.get("response_types", ["code"]) != ["code"]
                or not isinstance(metadata.get("redirect_uris"), list) or not metadata["redirect_uris"]):
            raise OAuthError("invalid_client_metadata")
        for template in self.templates:
            requested = metadata["redirect_uris"]
            if (metadata.get("client_name") != template["client_name"] or len(requested) != len(template["redirect_uris"])
                    or not all(any(redirect_matches(uri, value) for uri in template["redirect_uris"]) for value in requested)
                    or len(set(requested)) != len(requested)):
                continue
            # 動的loopback portごとにclientを増やさず、固定templateにつき1clientだけ保存する。
            client_id = "dcr-" + token_hash(json.dumps(template, sort_keys=True, separators=(",", ":")))
            record = {"client_id": client_id, "name": template["client_name"], "redirect_uris": template["redirect_uris"],
                "auth_method": "none", "secret_hash": None, "enabled": True}
            def save(tx):
                existing = tx.get("oauth_clients", token_hash(client_id))
                if existing is not None and existing != record: raise OAuthError("invalid_client_metadata")
                if existing is None: tx.put("oauth_clients", token_hash(client_id), record)
            self.core.store.atomic(save)
            return {**metadata, "client_id": client_id, "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
        raise OAuthError("invalid_client_metadata")
