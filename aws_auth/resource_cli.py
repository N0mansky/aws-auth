"""Noninteractive resource command dispatch, separate from authentication UI."""

import json
import os
import subprocess
import sys

from .rds_manager import RDSManager
from .tunnel_manager import TunnelManager
from .diagnostics import diagnose
from .credential_service import ensure_profile_credentials
from .aws_session import resolve_profile
from .user_interface import UserInterface
from .bridge_manager import BridgeManager
from .database_client import connect_postgres, root_certificate, validate_client


def run_resource_command(args) -> int:
    try:
        if args.command == "exec":
            argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            if not argv:
                raise ValueError("A command is required after --")
            ensure_profile_credentials(args.profile)
            env = os.environ.copy()
            for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
                        "AWS_DEFAULT_PROFILE"):
                env.pop(key, None)
            env["AWS_PROFILE"] = args.profile
            return subprocess.run(argv, env=env, check=False).returncode
        if args.command == "doctor":
            result = diagnose(args.profile, args.region, args.target, args.local_port)
            if args.json:
                print(json.dumps(result))
            else:
                for check in result["checks"]:
                    print(f"{'OK' if check['ok'] else 'FAIL'} {check['check']}: {check['detail']}")
                print(result["network_note"])
            return 0 if result["success"] else 1
        profile = resolve_profile(args.profile)
        if profile:
            ensure_profile_credentials(profile)
        manager = RDSManager(profile, args.region)
        if args.rds_command == "list":
            databases = manager.list_databases()
            if args.json:
                print(json.dumps({"profile": manager.profile_name, "region": manager.region, "databases": databases}))
            else:
                UserInterface.display_rds_databases(databases, manager.region)
            return 0
        db = manager.connection(args.identifier, args.reader, args.kind)
        if args.rds_command == "token":
            # Secret output is only available through this explicit CLI command.
            token = manager.auth_token(db, args.username)
            print(json.dumps({"token": token}) if args.json else token)
            return 0
        if args.json:
            raise ValueError("rds connect is a foreground session; use rds list --json for discovery")
        if args.remember_via and not args.via:
            raise ValueError("--remember-via requires --via INSTANCE_ID")
        if args.choose_via and args.via:
            raise ValueError("Use either --choose-via or --via")
        certificate = None
        if args.username is not None:
            validate_client(db, args.username)
            certificate = root_certificate(args.sslrootcert)
        local_port = args.local_port if args.local_port is not None else db['port']
        target = BridgeManager(manager.session, manager.region).select(
            db, explicit=args.via, remember=args.remember_via, choose=args.choose_via)
        print(f"Forwarding local port {local_port} to {db['endpoint']}:{db['port']} via {target}.", flush=True)
        tunnel = TunnelManager(manager.profile_name, manager.region)
        if args.username is not None:
            return connect_postgres(manager, tunnel, target, db, args.username, args.database, local_port, certificate)
        print("Keep TLS hostname verification enabled using the database endpoint. Press Ctrl+C to stop.", flush=True)
        return tunnel.start(
            target, db["endpoint"], db["port"], local_port)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if getattr(args, "json", False):
            print(json.dumps({"success": False, "error": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
