# Model Context Protocol (MCP) Integration Guide

Configure your MCP client to launch `aws-auth --mcp` over stdio. For clients that use an `mcpServers` configuration, such as Claude Desktop and Cursor, use:

```json
{
  "mcpServers": {
    "aws-auth": {
      "command": "aws-auth",
      "args": ["--mcp"]
    }
  }
}
```

If the client cannot find `aws-auth`, set `command` to the absolute path to the executable (including for a virtual environment). The Python package also provides `aws-auth-mcp` as an equivalent command with no arguments.

## Recovering from expired AWS credentials

On `ExpiredToken` or `ExpiredTokenException`, call `aws_ensure_credentials` for the profile
that failed. Retry the failed operation once after success. If the tool reports
`expired_requires_login`, ask the user to run `aws-auth` in a terminal and select the same
account and role. An STS verification failure alone does not mean browser login is required.

## 🧰 Available MCP Tools

| Tool Name | Parameters | Purpose |
| :--- | :--- | :--- |
| `aws_list_profiles` | None | Lists all configured AWS profiles in `~/.aws/credentials` and indicates the default. |
| `aws_switch_profile` | `profile_name` (string) | Selects a named profile for this MCP server; leaves default credentials and terminal profiles untouched. |
| `aws_get_caller_identity` | `profile_name` (optional) | Returns active AWS Account ID, IAM User/Role ARN, and UserId. |
| `aws_ensure_credentials` | `profile_name` (optional) | Renews the exact AWS role using cached SSO authentication and verifies it with STS. Never prompts. |
| `aws_get_session_env` | `profile_name`, `include_credentials` (optional) | Returns profile/region environment by default. Raw credentials require explicit `include_credentials=true`. |
| `aws_list_ec2_instances` | `profile_name`, `region` | Lists EC2 instances (ID, State, Public/Private IPs, Name tags). |
| `aws_list_eks_clusters` | `profile_name`, `region`, `update_kubeconfig` | Lists clusters and optionally updates kubeconfig for active clusters. |
| `aws_update_kubeconfig` | `cluster_name`, `region`, `profile_name` | Automatically executes `aws eks update-kubeconfig` to configure local `~/.kube/config`. |
| `aws_list_rds_databases` | `profile_name`, `region` (optional) | Lists Aurora cluster and standalone RDS endpoints without fetching passwords or tokens. |
| `aws_connection_diagnostics` | `profile_name`, `region`, `target`, `local_port` (optional) | Checks identity, dependencies, local port availability, and SSM target prerequisites. |

Omitted profiles use the MCP server's selected profile, then normal active-profile resolution. Explicit profile arguments take precedence. Regions use the environment/profile defaults when omitted. MCP discovery and diagnostics do not start tunnels or run SQL.

## Database access for agents

MCP discovers database endpoints but does not generate database tokens. See [connecting a driver over VPN](RDS_ACCESS.md#agents-and-database-clients-over-vpn) or [connecting through an SSM tunnel](RDS_ACCESS.md#connect--token-for-an-agents-database-driver). Keep tokens out of chat and logs.
