from django.test import TestCase

from resqvision.settings import _derive_hosts_and_origins, _postgres_from_url


class WebShellTests(TestCase):
    def test_homepage_renders_application_shell_and_sets_csrf_cookie(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ResQVision")
        self.assertIn("csrftoken", response.cookies)

    def test_health_endpoint_returns_ok(self):
        response = self.client.get("/health/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_missing_route_returns_not_found(self):
        response = self.client.get("/does-not-exist/")
        self.assertEqual(response.status_code, 404)


class DeploymentConfigTests(TestCase):
    def test_public_url_populates_allowed_hosts_and_csrf_origins(self):
        hosts, origins = [], []
        with self.settings():
            import os
            prev = os.environ.get("PUBLIC_URL")
            os.environ["PUBLIC_URL"] = "https://resqvision.example.com/"
            try:
                _derive_hosts_and_origins(hosts, origins)
            finally:
                if prev is None:
                    os.environ.pop("PUBLIC_URL", None)
                else:
                    os.environ["PUBLIC_URL"] = prev
        self.assertEqual(hosts, ["resqvision.example.com"])
        self.assertEqual(origins, ["https://resqvision.example.com"])

    def test_postgres_from_database_url(self):
        cfg = _postgres_from_url("postgresql://rvuser:p%40ss@db.example.com:5433/rvdb?sslmode=require")
        self.assertEqual(cfg["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(cfg["NAME"], "rvdb")
        self.assertEqual(cfg["USER"], "rvuser")
        self.assertEqual(cfg["PASSWORD"], "p@ss")
        self.assertEqual(cfg["HOST"], "db.example.com")
        self.assertEqual(cfg["PORT"], "5433")
        self.assertEqual(cfg["OPTIONS"], {"sslmode": "require"})
