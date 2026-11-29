"""Read-only local and AWS connectivity prerequisite checks."""

import shutil

import boto3

from .aws_session import CLIENT_CONFIG, resolve_profile, resolve_region
from .tunnel_manager import port_available


def diagnose(profile_name=None, region=None, target=None, local_port=None):
    profile = resolve_profile(profile_name)
    session = boto3.Session(profile_name=profile)
    region = resolve_region(region, session)
    checks = []
    for executable in ("aws", "session-manager-plugin"):
        found = shutil.which(executable)
        checks.append({"check": executable, "ok": bool(found), "detail": found or "Not installed"})
    try:
        identity = session.client("sts", region_name=region, config=CLIENT_CONFIG).get_caller_identity()
        checks.append({"check": "identity", "ok": True,
                       "detail": {key: identity[key] for key in ("Account", "Arn")}})
    except Exception as exc:
        checks.append({"check": "identity", "ok": False, "detail": str(exc)})
    if local_port is not None:
        checks.append({"check": "local_port", "ok": port_available(local_port), "detail": local_port})
    if target:
        try:
            response = session.client("ssm", region_name=region, config=CLIENT_CONFIG).describe_instance_information(
                Filters=[{"Key": "InstanceIds", "Values": [target]}])
            nodes = response.get("InstanceInformationList", [])
            node = nodes[0] if nodes else {}
            version = tuple(int(part) for part in node.get("AgentVersion", "0").split("."))
            checks.append({"check": "ssm_target", "ok": node.get("PingStatus") == "Online" and version >= (3, 1, 1374, 0),
                           "detail": {"target": target, "status": node.get("PingStatus", "Not registered"),
                                      "agent_version": node.get("AgentVersion")}})
        except Exception as exc:
            checks.append({"check": "ssm_target", "ok": False, "detail": str(exc)})
    return {"success": all(item["ok"] for item in checks), "profile": profile, "region": region,
            "checks": checks,
            "network_note": "Database DNS, routes, and security-group reachability must be verified from the SSM target."}
