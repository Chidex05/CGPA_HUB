import unittest

from database import _postgres_connection_diagnostic


class PostgresConnectionDiagnosticTests(unittest.TestCase):
    def test_dns_failure_reports_safe_actionable_diagnostic(self):
        error = RuntimeError(
            "[Errno 11001] getaddrinfo failed for private-user:private-password"
        )

        diagnostic = _postgres_connection_diagnostic(error)

        self.assertIn("hostname resolution failed", diagnostic)
        self.assertIn("DNS/network access", diagnostic)
        self.assertNotIn("private-user", diagnostic)
        self.assertNotIn("private-password", diagnostic)

    def test_ssl_failure_is_distinguished(self):
        diagnostic = _postgres_connection_diagnostic(
            RuntimeError("SSL certificate verification failed")
        )

        self.assertIn("SSL negotiation failed", diagnostic)

    def test_unknown_failure_does_not_echo_exception_details(self):
        diagnostic = _postgres_connection_diagnostic(
            RuntimeError("unexpected failure containing a secret token")
        )

        self.assertIn("PostgreSQL connection failed", diagnostic)
        self.assertNotIn("secret token", diagnostic)


if __name__ == "__main__":
    unittest.main()
