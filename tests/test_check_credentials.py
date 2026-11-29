"""Unit tests for the credential and secret scanner (scripts/check_credentials.py)."""

import unittest
import subprocess
from pathlib import Path
from scripts.check_credentials import (
    scan_content,
    scan_commit_message,
    check_file_path,
    is_suppressed,
    is_known_safe,
    mask_secret,
)


class TestCredentialChecker(unittest.TestCase):
    """Test suite for credential check logic."""

    def test_aws_access_key_detection(self):
        # Construct fake keys dynamically to avoid triggering scanners on test files
        fake_akia = "AKIA" + "1234567890ABCDEF"
        content = f"aws_key = '{fake_akia}'"
        findings = scan_content(content, "some_file.py")
        self.assertEqual(len(findings), 1)
        self.assertIn("AWS Access Key ID", findings[0]["rule"])

    def test_aws_session_key_detection(self):
        fake_asia = "ASIA" + "1234567890ABCDEF"
        content = f"aws_temp_key = '{fake_asia}'"
        findings = scan_content(content, "some_file.py")
        self.assertEqual(len(findings), 1)
        self.assertIn("AWS Access Key ID", findings[0]["rule"])

    def test_private_key_detection(self):
        content = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA..."  # pragma: allowlist secret
        findings = scan_content(content, "key_file.txt")
        self.assertGreaterEqual(len(findings), 1)
        self.assertEqual(findings[0]["rule"], "Private Key Header")

    def test_encrypted_and_putty_key_detection(self):
        encrypted_header = "-----BEGIN ENCRYPTED " + "PRIVATE KEY-----\nMIIFDjBABgkqhkiG9w0BBQ0w..."
        findings = scan_content(encrypted_header, "key_file.txt")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["rule"], "Private Key Header")

        putty_header = "PuTTY-User-Key-" + "File-2: ssh-rsa"
        findings = scan_content(putty_header, "key_file.ppk.txt")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["rule"], "Private Key Header")

    def test_github_pat_detection(self):
        fake_pat = "ghp_" + "a" * 36
        content = f"GITHUB_TOKEN = '{fake_pat}'"
        findings = scan_content(content, "config.py")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["rule"], "GitHub Personal Access Token")

    def test_azure_pat_detection(self):
        # 84-char v2 Azure DevOps PAT format
        fake_v2_pat = ("a" * 52) + "AAAA" + ("b" * 24) + "AA" + "cd"
        findings = scan_content(f"token = '{fake_v2_pat}'", "config.py")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["rule"], "Azure DevOps Personal Access Token")

        # 52-char base32 legacy Azure DevOps PAT format
        fake_b32_pat = "a2b3c4d5e6f7g" * 4
        findings = scan_content(f"token = '{fake_b32_pat}'", "config.py")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["rule"], "Azure DevOps Personal Access Token")

        # Named Azure/ADO PAT variable assignment
        fake_named_pat = "example_" + "SecretPatValue_123456"
        findings = scan_content(f"AZURE_PAT = '{fake_named_pat}'", "config.py")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["rule"], "Azure DevOps Personal Access Token")

    def test_gitlab_pat_detection(self):
        fake_glpat = "glpat-" + "a1b2c3d4e5f6g7h8i9j0"
        findings = scan_content(f"GITLAB_TOKEN = '{fake_glpat}'", "config.py")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["rule"], "GitLab Personal Access Token")

    def test_url_embedded_credentials_detection(self):
        fake_url = "https://" + "user:secret_pat@dev.azure.com/org/proj/_git/repo"
        findings = scan_content(f"remote = '{fake_url}'", "remote.txt")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["rule"], "URL Embedded Credentials")

    def test_suppression_directives(self):
        fake_akia = "AKIA" + "9999999999ABCDEF"
        line1 = f"key = '{fake_akia}' # pragma: allowlist secret"
        line2 = f"key = '{fake_akia}' # nosec"
        self.assertTrue(is_suppressed(line1))
        self.assertTrue(is_suppressed(line2))

        findings = scan_content(line1, "module.py")
        self.assertEqual(len(findings), 0)

    def test_blocked_file_patterns(self):
        self.assertIsNotNone(check_file_path("server.pem"))
        self.assertIsNotNone(check_file_path("private.key"))
        self.assertIsNotNone(check_file_path("deploy.ppk"))
        self.assertIsNotNone(check_file_path(".env"))
        self.assertIsNotNone(check_file_path(".env.production"))
        self.assertIsNotNone(check_file_path("sso_access_token.json"))
        self.assertIsNotNone(check_file_path("id_ecdsa"))
        self.assertIsNotNone(check_file_path("id_dsa"))
        self.assertIsNotNone(check_file_path(".git-credentials"))
        self.assertIsNotNone(check_file_path(".netrc"))
        self.assertIsNone(check_file_path("README.md"))
        self.assertIsNone(check_file_path("aws_auth/cli.py"))

    def test_mask_secret(self):
        test_key = "AKIA" + "1234567890ABCDEF"  # pragma: allowlist secret
        self.assertEqual(mask_secret(test_key), "AKIA...CDEF")

    def test_database_handoff_files_are_blocked_and_ignored(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("session.credentials.json", "nested/session.credentials.json",
                     "session.credentials.json.lock"):
            with self.subTest(name=name):
                self.assertIsNotNone(check_file_path(name))
                result = subprocess.run(
                    ["git", "check-ignore", "--quiet", "--no-index", name],
                    cwd=root, check=False,
                )
                self.assertEqual(result.returncode, 0)
    def test_sensitive_policy_detection(self):
        blocked_name = "internal-release-admin"
        content = f"profile_name = '{blocked_name}'"
        findings = scan_content(content, "aws_auth/some_file.py")
        self.assertEqual(len(findings), 1)
        self.assertIn("Sensitive Policy Violation", findings[0]["rule"])

    def test_scan_commit_message_blocked_terms(self):
        blocked_name = "internal-release-admin"
        msg = f"feat: add support for {blocked_name} profile"
        findings = scan_commit_message(msg)
        self.assertEqual(len(findings), 1)
        self.assertIn("Sensitive Commit Policy Violation", findings[0]["rule"])

    def test_scan_commit_message_clean(self):
        msg = "feat: add support for staging-admin profile"
        findings = scan_commit_message(msg)
        self.assertEqual(len(findings), 0)


if __name__ == "__main__":
    unittest.main()

