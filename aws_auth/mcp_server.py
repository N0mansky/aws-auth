"""Model Context Protocol (MCP) Server for AWS SSO Authentication and Context Switching."""

import logging
import sys
from contextlib import redirect_stdout
from typing import Optional, Dict, Any

from mcp.server.mcpserver import MCPServer

from aws_auth.credentials_manager import CredentialsManager
from aws_auth.caller_identity import get_caller_identity
from aws_auth.ec2_manager import EC2Manager
from aws_auth.eks_manager import EKSManager
from aws_auth.credential_service import LoginRequiredError, ensure_profile_credentials
from aws_auth.aws_session import resolve_profile, resolve_region

mcp_server = MCPServer(
    "aws-auth",
    instructions=(
        "For aws-auth managed profiles, call aws_ensure_credentials with the same profile "
        "after an AWS ExpiredToken or ExpiredTokenException. Retry the failed operation "
        "once after success. For shell commands use aws-auth exec --profile PROFILE -- COMMAND. "
        "If terminal login is required, ask the user to run aws-auth for the same account and role."
    ),
)
_selected_profile: Optional[str] = None


def _profile(profile_name=None):
    return resolve_profile(profile_name or _selected_profile)


@mcp_server.tool()
def aws_list_profiles() -> Dict[str, Any]:
    """List all available local AWS profiles, current active default profile, and configured regions."""
    cm = CredentialsManager()
    default_profile = cm.get_default_profile_name()
    
    profiles_info = {}
    for profile in cm.get_existing_profiles():
        info = cm.get_profile_info(profile)
        profiles_info[profile] = {
            "region": info.get("region", "us-east-1") if info else "us-east-1",
            "is_default": (profile == default_profile or profile == "default"),
            "has_credentials": bool(info and "aws_access_key_id" in info)
        }
    
    return {
        "success": True,
        "default_profile": default_profile or "default",
        "profiles": profiles_info
    }


@mcp_server.tool()
def aws_switch_profile(profile_name: str) -> Dict[str, Any]:
    """Select a named profile for this MCP server without modifying default credentials.
    
    Args:
        profile_name: Name of the AWS profile to use in subsequent tool calls.
    """
    cm = CredentialsManager()
    if not cm.profile_exists(profile_name):
        existing_profiles = sorted(cm.get_existing_profiles())
        return {
            "success": False,
            "error": f"Profile '{profile_name}' not found. Available profiles: {existing_profiles}"
        }
    
    global _selected_profile
    _selected_profile = profile_name
    identity = get_caller_identity(profile_name=profile_name)
    return {
        "success": True,
        "message": f"Selected profile '{profile_name}' for this MCP server",
        "active_profile": profile_name,
        "identity": identity
    }


@mcp_server.tool()
def aws_get_caller_identity(profile_name: Optional[str] = None) -> Dict[str, Any]:
    """Get current AWS caller identity (Account ID, IAM Role/User ARN, User ID) using STS.
    
    Args:
        profile_name: Optional profile name; otherwise uses the MCP server's selected profile.
    """
    profile_name = _profile(profile_name)
    identity = get_caller_identity(profile_name=profile_name)
    if identity:
        return {
            "success": True,
            "profile": profile_name or "default",
            "identity": identity
        }
    else:
        return {
            "success": False,
            "profile": profile_name or "default",
            "error": "Could not retrieve caller identity. If credentials expired, call aws_ensure_credentials for the same profile."
        }


@mcp_server.tool()
def aws_get_session_env(profile_name: Optional[str] = None, include_credentials: bool = False) -> Dict[str, Any]:
    """Get profile environment; raw credentials require explicit include_credentials=True.
    
    Args:
        profile_name: AWS profile name (defaults to the selected or active profile).
        include_credentials: Explicitly include sensitive raw credentials in the response.
    """
    target_profile = _profile(profile_name) or "default"
    cm = CredentialsManager()
    creds = cm.get_unmasked_profile_credentials(target_profile)
    
    if not creds:
        return {
            "success": False,
            "error": f"Profile '{target_profile}' not found or has no credentials."
        }
    
    env_vars = {
        "AWS_DEFAULT_REGION": creds.get("region", "us-east-1"),
        "AWS_REGION": creds.get("region", "us-east-1"),
        "AWS_PROFILE": target_profile
    }
    if include_credentials:
        env_vars.update({
            "AWS_ACCESS_KEY_ID": creds.get("aws_access_key_id", ""),
            "AWS_SECRET_ACCESS_KEY": creds.get("aws_secret_access_key", ""),
            "AWS_SESSION_TOKEN": creds.get("aws_session_token", ""),
        })
    
    return {
        "success": True,
        "profile": target_profile,
        "env": env_vars
    }


@mcp_server.tool()
def aws_ensure_credentials(profile_name: Optional[str] = None) -> Dict[str, Any]:
    """Recover from AWS ExpiredToken errors: renew the same profile noninteractively and verify with STS.
    
    Args:
        profile_name: AWS profile name (defaults to the selected or active profile).
    """
    target_profile = _profile(profile_name) or "default"
    # Renew within the expiration margin even if STS still accepts the old keys.
    try:
        ensure_profile_credentials(target_profile)
        renewed_identity = get_caller_identity(profile_name=target_profile)
        if renewed_identity:
            return {
                "success": True,
                "status": "valid",
                "profile": target_profile,
                "identity": renewed_identity,
                "message": "AWS role credentials are valid and verified."
            }
        else:
            return {
                "success": False,
                "status": "identity_unverified",
                "profile": target_profile,
                "message": "Could not verify the profile with STS; SSO expiration is not confirmed."
            }
    except LoginRequiredError:
        return {
            "success": False,
            "status": "expired_requires_login",
            "profile": target_profile,
            "error": f"Terminal login required for profile '{target_profile}'.",
            "message": "Ask the user to run aws-auth in a terminal for the same account and role.",
        }
    except Exception as e:
        return {
            "success": False,
            "error": f"Failed during credential validation / refresh: {str(e)}"
        }


@mcp_server.tool()
def aws_list_ec2_instances(region: Optional[str] = None, profile_name: Optional[str] = None) -> Dict[str, Any]:
    """List EC2 instances in a specific AWS region using the specified profile.
    
    Args:
        region: AWS region (e.g. 'us-east-1', 'us-west-2')
        profile_name: AWS profile name to use (defaults to the selected or active profile).
    """
    try:
        profile_name = _profile(profile_name)
        ec2_mgr = EC2Manager(profile_name)
        region = resolve_region(region, ec2_mgr.session)
        instances = ec2_mgr.list_instances(region)
        return {
            "success": True,
            "region": region,
            "profile": profile_name,
            "count": len(instances),
            "instances": instances
        }
    except Exception as e:
        return {
            "success": False,
            "region": region,
            "profile": profile_name,
            "error": str(e)
        }


@mcp_server.tool()
def aws_list_eks_clusters(region: Optional[str] = None, profile_name: Optional[str] = None, update_kubeconfig: bool = False) -> Dict[str, Any]:
    """List EKS clusters in a specific AWS region and optionally configure local ~/.kube/config.
    
    Args:
        region: AWS region (e.g. 'us-east-1', 'us-west-2')
        profile_name: AWS profile name to use (defaults to the selected or active profile).
        update_kubeconfig: If True, automatically configures kubeconfig for found clusters
    """
    try:
        profile_name = _profile(profile_name)
        eks_mgr = EKSManager(profile_name)
        region = resolve_region(region, eks_mgr.session)
        clusters = eks_mgr.list_clusters(region)
        
        kubeconfig_results = {}
        if update_kubeconfig and clusters:
            for cluster in clusters:
                c_name = cluster.get("name")
                if cluster.get("status") == "ACTIVE" and c_name:
                    with redirect_stdout(sys.stderr):
                        kubeconfig_results[c_name] = eks_mgr.connect_to_cluster(cluster, region)
        
        return {
            "success": True,
            "region": region,
            "profile": profile_name,
            "count": len(clusters),
            "clusters": clusters,
            "kubeconfig_configured": kubeconfig_results if update_kubeconfig else None
        }
    except Exception as e:
        return {
            "success": False,
            "region": region,
            "profile": profile_name,
            "error": str(e)
        }


@mcp_server.tool()
def aws_update_kubeconfig(cluster_name: str, region: Optional[str] = None, profile_name: Optional[str] = None) -> Dict[str, Any]:
    """Configure local kubeconfig to connect to a specific EKS cluster.
    
    Args:
        cluster_name: Name of the EKS cluster
        region: AWS region of the cluster
        profile_name: AWS profile name to authenticate with
    """
    try:
        profile_name = _profile(profile_name)
        eks_mgr = EKSManager(profile_name)
        region = resolve_region(region, eks_mgr.session)
        cluster_obj = {"name": cluster_name, "status": "ACTIVE"}
        with redirect_stdout(sys.stderr):
            success = eks_mgr.connect_to_cluster(cluster_obj, region)
        return {
            "success": success,
            "cluster": cluster_name,
            "region": region,
            "profile": profile_name,
            "message": f"Successfully configured kubeconfig context for '{cluster_name}'" if success else "Failed to configure kubeconfig"
        }
    except Exception as e:
        return {
            "success": False,
            "cluster": cluster_name,
            "error": str(e)
        }


@mcp_server.tool()
def aws_list_rds_databases(region: Optional[str] = None, profile_name: Optional[str] = None) -> Dict[str, Any]:
    """Discover Aurora clusters and standalone RDS instances without fetching secrets."""
    from .rds_manager import RDSManager
    try:
        manager = RDSManager(_profile(profile_name), region)
        databases = manager.list_databases()
        return {"success": True, "profile": manager.profile_name, "region": manager.region,
                "databases": databases, "count": len(databases)}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@mcp_server.tool()
def aws_connection_diagnostics(profile_name: Optional[str] = None, region: Optional[str] = None,
                               target: Optional[str] = None, local_port: Optional[int] = None) -> Dict[str, Any]:
    """Check identity, local dependencies, and SSM prerequisites without starting a session."""
    from .diagnostics import diagnose
    try:
        return diagnose(_profile(profile_name), region, target, local_port)
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def main():
    """Run the MCP server over stdio."""
    # Suppress informational logs on stdout so MCP json-rpc protocol is clean
    logging.basicConfig(level=logging.WARNING)
    mcp_server.run(transport='stdio')


if __name__ == "__main__":
    main()
