"""Consistent named-profile and region resolution for resource operations."""

import os
import shlex
from typing import Optional

from botocore.config import Config as ClientConfig

from .credentials_manager import CredentialsManager, SSO_METADATA_KEYS


CLIENT_CONFIG = ClientConfig(
    connect_timeout=5, read_timeout=30,
    retries={"mode": "standard", "max_attempts": 4},
)


def resolve_profile(profile_name: Optional[str] = None) -> Optional[str]:
    manager = CredentialsManager()
    profile = profile_name or manager.get_active_profile()
    existing = manager.get_unmasked_profile_credentials(profile) if profile else None
    if existing and all(existing.get(key) for key in (*SSO_METADATA_KEYS, "expiration")):
        manager.migrate_legacy_sso_metadata(profile)
    return profile


def resolve_region(region: Optional[str], session) -> str:
    return (region or os.environ.get("AWS_REGION") or
            os.environ.get("AWS_DEFAULT_REGION") or session.region_name or "us-east-1")


def profile_export_command(profile_name: str) -> str:
    if os.name == 'nt':
        return "$env:AWS_PROFILE = '" + profile_name.replace("'", "''") + "'"
    return 'export AWS_PROFILE=' + shlex.quote(profile_name)


def prepare_managed_profile(profile_name: Optional[str] = None) -> Optional[str]:
    """Renew locally stored role credentials; leave native SDK providers to AWS."""
    profile = resolve_profile(profile_name)
    stored = CredentialsManager().get_unmasked_profile_credentials(profile) if profile else None
    if stored and stored.get('aws_access_key_id'):
        from .credential_service import ensure_profile_credentials
        ensure_profile_credentials(profile)
    return profile
