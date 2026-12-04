"""Noninteractive renewal of the exact named profile's AWS role credentials."""

from datetime import datetime, timezone
import os

from .credentials_manager import CredentialsManager, SSO_METADATA_KEYS, SSO_METADATA_PREFIX
from .caller_identity import get_caller_identity


class LoginRequiredError(ValueError):
    """The named profile needs an interactive aws-auth login."""


def _login_error(cm, profile_name, message):
    saved = cm.get_current_profile()
    selected = os.environ.get('AWS_PROFILE')
    if (selected == profile_name and isinstance(saved, str) and saved and saved != selected):
        from .aws_session import profile_export_command
        message += (
            f" AWS_PROFILE still selects '{selected}', while the most recent login saved '{saved}'."
            f" To use that profile, pass --profile {saved} for RDS/doctor or run "
            f"{profile_export_command(saved)} in your shell. Direct Python/binary invocations"
            " cannot update the parent shell."
        )
    return LoginRequiredError(message)


def ensure_profile_credentials(profile_name: str):
    cm = CredentialsManager()
    creds = cm.get_unmasked_profile_credentials(profile_name)
    if not creds or not creds.get("aws_access_key_id"):
        raise _login_error(cm, profile_name, f"No credentials for profile '{profile_name}'. Run aws-auth to log in.")
    if all(creds.get(key) for key in (*SSO_METADATA_KEYS, "expiration")):
        cm.migrate_legacy_sso_metadata(profile_name)
        creds = cm.get_unmasked_profile_credentials(profile_name)
    expiration = creds.get("expiration")
    if expiration:
        try:
            expires = datetime.fromisoformat(expiration.replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if (expires - datetime.now(timezone.utc)).total_seconds() > 300:
                return creds
        except ValueError:
            pass
    elif not creds.get("aws_session_token") or get_caller_identity(profile_name):
        # Static credentials have no expiration; validate legacy session credentials.
        return creds

    required = SSO_METADATA_KEYS
    metadata = {key: creds.get(SSO_METADATA_PREFIX + key, creds.get(key)) for key in required}
    if not all(metadata.values()):
        raise _login_error(cm, profile_name, f"Profile '{profile_name}' requires login with aws-auth to save renewal metadata.")

    from .auth_manager import AuthManager
    from .config import Config
    config = Config()
    config.SSO_START_URL = metadata["sso_start_url"]
    config.SSO_REGION = metadata["sso_region"]
    auth = AuthManager(config=config)
    info = auth.token_manager.get_token_info(sso_start_url=config.SSO_START_URL, use_cache=False)
    token = info.get("accessToken") if info and not info.get("isExpired", True) else None
    if not token:
        token = auth._attempt_token_refresh()
    if not token:
        raise _login_error(cm, profile_name, "SSO session expired. Run aws-auth in a terminal to log in.")
    renewed = auth.sso_client.get_role_credentials(
        token, metadata["sso_account_id"], metadata["sso_role_name"]
    )
    if int(renewed.get("expiration", 0)) / 1000 <= datetime.now(timezone.utc).timestamp() + 300:
        raise ValueError("AWS returned role credentials too close to expiration")
    renewed = dict(renewed, **metadata)
    cm.write_credentials([profile_name], renewed, creds.get("region", "us-east-1"))
    return cm.get_unmasked_profile_credentials(profile_name)
