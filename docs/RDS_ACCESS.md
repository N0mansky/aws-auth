# Private Aurora and RDS access

`aws-auth` 1.3 adds database discovery, foreground SSM port forwarding, explicit IAM database token generation, and connection diagnostics. It uses existing infrastructure and never provisions an EC2 bridge, changes security groups, or makes a database public.

## Prerequisites

- A named AWS profile with current credentials. New interactive logins save account/role metadata so expired credentials can be renewed without browser prompts while the SSO session permits it.
- AWS CLI and the Session Manager plugin on the local machine.
- An SSM-managed EC2 instance with agent version **3.1.1374.0 or later**, online in the selected account and region. Its instance role and outbound connectivity must support Systems Manager.
- The bridge must resolve the database endpoint and reach its port through the VPC network. The database security group should permit the bridge's security group on the database port. Routing, network ACLs, and bridge egress must also allow the connection.
- A database user/password or an IAM-enabled database and user. AWS SSO credentials alone do not grant SQL access.

The instance can be in the same VPC or another connected network. Same-VPC placement alone does not establish reachability.

Role-renewal metadata uses application-specific `aws_auth_sso_*` keys in the shared credentials file. Reserved `sso_*` keys would make the AWS SDK select its native SSO provider and look for a separate AWS CLI token cache. Affected profiles from the initial implementation are migrated automatically when selected for resource or identity operations; saved keys and expiration remain unchanged. Native SSO-only profiles are not migrated.

## Commands

### One-command PostgreSQL login

```bash
aws-auth rds connect staging-db --username db_user --database appdb
```

With `--username`, the command opens a background SSM tunnel, waits up to 30 seconds for its local listener, generates an IAM token against the actual database endpoint and port, and starts interactive `psql`. `--database` defaults to `postgres`. Use `\q` to exit; the tunnel closes automatically on exit or failure. A 15-second PostgreSQL connection timeout bounds database connection attempts. An open local listener alone does not prove the bridge can reach the database.

Install the PostgreSQL client (`psql`) first; it is an optional external dependency, like the AWS CLI and Session Manager plugin. On Debian/Ubuntu use `sudo apt-get install postgresql-client`. This mode supports PostgreSQL and Aurora PostgreSQL with IAM authentication enabled, a SQL user granted `rds_iam` plus appropriate SQL privileges, and scoped `rds-db:connect` authorization. It never enables IAM authentication or modifies database users automatically. Without `--username`, `rds connect` retains its foreground tunnel behavior for GUI clients or other database engines.

TLS uses `verify-full`, the real endpoint for certificate verification, and `127.0.0.1` for the forwarded address. The AWS global RDS CA bundle is downloaded over verified HTTPS on first use, validated, and atomically cached at `~/.aws-auth/rds-global-bundle.pem`. Provide `--sslrootcert /path/to/bundle.pem` to use a different or updated bundle; delete the cached bundle to download it again. Token signing always uses the remote database port, even with `--local-port 15432`.

The token is never printed or included in subprocess arguments or environment variables. It is written atomically to a mode-0600 temporary PostgreSQL password file inside a private temporary directory, passed using `PGPASSFILE`, and removed when `psql` exits or fails. Inherited PostgreSQL environment settings are excluded, and personal `psql` startup scripts are skipped so they cannot override the connection setup. Forcefully killing the parent process can prevent temporary-file cleanup.

`rds list` displays a bordered, numbered table with identifier, kind, engine, status, full endpoint, port, and IAM authentication. An empty result shows a message for the selected region. Use `--json` for machine-readable discovery.

```bash
aws-auth rds list --profile staging-admin --region us-east-1 --json
aws-auth doctor --profile staging-admin --region us-east-1 --target i-0123456789abcdef0 --local-port 15432
aws-auth rds connect staging-db --profile staging-admin --region us-east-1 --via i-0123456789abcdef0 --local-port 15432
```

### Remember or discover a bridge

For an existing bridge, save it once:

```bash
aws-auth rds connect staging-db --profile staging-admin --via i-0123456789abcdef0 --remember-via
aws-auth rds connect staging-db --profile staging-admin
```

The local port defaults to the database port. Use `--local-port 15432` when that port is occupied or when running multiple tunnels. Explicit `--via` always overrides the saved choice; it updates the saved choice only with `--remember-via`.

Without a saved choice, discovery considers all running EC2 instances in the selected account and region. Only online SSM nodes with agent version 3.1.1374.0 or later qualify. The CLI randomly selects a qualifying instance and saves it automatically, without tags or interactive prompts. Use `--choose-via` to discover and pick again. If a saved bridge is unavailable, the CLI automatically discovers a replacement. To use a specific host, pass `--via INSTANCE_ID`.

Selections are stored atomically with mode 0600 in `~/.aws-auth/rds_bridges.json`, scoped by verified AWS account, region, database kind, and database identifier. Writer and reader connections share the choice. Profiles accessing the same account share this preference; IAM still controls whether each role can open the session.

Discovery additionally requires `ec2:DescribeInstances`, `ssm:DescribeInstanceInformation`, and `sts:GetCallerIdentity`; remembering an explicit bridge needs the latter two. Plain explicit `--via` retains the original permissions without discovery or preference writes. Restrict IAM session permissions and bridge network access separately. Discovery does not prove database DNS or network reachability, and candidates may be in different VPCs. If the selected instance cannot reach the database, use `--via` to specify a reachable instance.

Developers already connected through Client VPN can connect their database client directly to the private endpoint shown by `rds list`; no SSM bridge is needed for that path.

The connection path is local client → local forwarded port → SSM-managed instance → private database endpoint. The tunnel runs in the foreground; Ctrl+C stops the local process group. No inbound SSH rule or SSH key is needed. SSM uses the `AWS-StartPortForwardingSessionToRemoteHost` document. The host resolves from the bridge, not the laptop.

Use `--reader` for an Aurora reader endpoint. Cluster members are omitted from the standalone-instance list to avoid duplicate entries. If a cluster and standalone instance share an identifier, specify `--kind cluster` or `--kind instance`. Provisioning databases without endpoints produce an error when selected.

Pass `--profile`, `--region`, and `--json` after the operation as shown. Omitted profiles use the current terminal profile or saved active profile. Omitted regions use `AWS_REGION`, `AWS_DEFAULT_REGION`, the selected profile, then `us-east-1`. `rds connect` does not support JSON output because AWS CLI and the plugin own the foreground session.

An existing `AWS_PROFILE` overrides the most recent saved login. Direct invocations such as `python aws-auth.py` cannot update the parent shell. To use the most recent login, explicitly pass its name with `--profile`, or run `export AWS_PROFILE="$(cat ~/.aws-auth/current_profile)"` in Bash/Zsh. PowerShell users can run `$env:AWS_PROFILE = (Get-Content "$HOME\.aws-auth\current_profile" -Raw).Trim()`. Then invoke `python aws-auth.py rds list` (the `rds` operation is an argument to the CLI entry point).

`doctor` checks local dependencies, STS identity, local port availability when requested, and SSM registration/status/agent version when a target is supplied. It returns exit code 1 for failed checks. It does **not** prove database reachability or database authentication; test these with a database client through the tunnel. A port check is advisory because another process can bind it before the tunnel starts.

## Database TLS and authentication

Keep certificate and hostname verification enabled. The database certificate identifies its real endpoint, not `localhost`.

For PostgreSQL clients using libpq, supply the database endpoint as `host` and loopback as `hostaddr`. With a tunnel on port 15432:

```bash
psql "host=writer.example.com hostaddr=127.0.0.1 port=15432 dbname=appdb user=db_user sslmode=verify-full sslrootcert=/path/to/rds-ca-bundle.pem"
```

Replace the example hostname with the endpoint returned by discovery and use the appropriate AWS RDS CA bundle. Enter the database password when prompted. GUI clients need an equivalent separation between the certificate hostname and tunnel address; consult their TLS settings. If they cannot separate these values, use an explicit local hostname mapping or a client-supported tunnel integration that preserves the actual hostname. Do not disable verification to accommodate the tunnel.

For IAM-enabled databases, explicitly generate an authentication token:

```bash
aws-auth rds token staging-db --profile staging-admin --region us-east-1 --username db_user
```

The token is signed against the selected real endpoint and its database port, not the forwarded local address/port. `--reader` selects the reader endpoint for both discovery and signing. Tokens last 15 minutes for establishing a connection; expiry does not close an established database session. Use the token as the client password with TLS enabled. Token output is sensitive: avoid shell tracing, logs, and shared transcripts. No token-generation tool is exposed through MCP.

## Permissions

Discovery requires `rds:DescribeDBClusters` and `rds:DescribeDBInstances`. Optional diagnostics use `ssm:DescribeInstanceInformation`. Opening a tunnel requires `ssm:StartSession` authorization for the chosen instance and the AWS port-forwarding document; session cleanup policies should permit `ssm:TerminateSession` for the user's sessions. The managed instance needs its own Systems Manager role, commonly `AmazonSSMManagedInstanceCore` or an equivalent scoped policy.

IAM database login additionally requires `rds-db:connect` for the actual database resource ID and SQL username, IAM authentication enabled on the database, and a properly configured SQL user. Token generation is local signing and does not prove those permissions or user configuration are correct. Password authentication does not require `rds-db:connect`.

## Architecture and verification

- `rds_manager.py` owns paginated discovery, endpoint selection, and token signing.
- `tunnel_manager.py` validates targets/ports and runs the foreground SSM subprocess with explicit profile and region.
- `diagnostics.py` reports prerequisites without changing AWS resources.
- `resource_cli.py` dispatches noninteractive resource operations.
- `credential_service.py` renews named role credentials within a 300-second expiry margin.

For isolated subprocess execution without copying keys into the parent shell:

```bash
aws-auth exec --profile dev-readonly -- aws sts get-caller-identity
```

This removes inherited AWS access keys and session tokens from the child environment and sets its named profile. The command's exit status is propagated. Install updated shell wrappers to prevent resource commands from changing the terminal's selected profile.

Run `make check` and `make build` to validate changes. The build target creates the standalone executable without installing it; `make install` performs the installer workflow.

## AWS references

- [Session Manager remote-host port forwarding](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-sessions-start.html#sessions-remote-port-forwarding)
- [Aurora IAM database authentication](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/UsingWithRDS.IAMDBAuth.html)
- [Connecting with IAM authentication](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/UsingWithRDS.IAMDBAuth.Connecting.html)
