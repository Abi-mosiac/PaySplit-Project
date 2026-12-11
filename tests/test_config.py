from __future__ import annotations

import unittest

from config import app_env, configured_database_url, validate_environment


class ProductionConfigurationTests(unittest.TestCase):
    def production_env(self, **overrides):
        values = {
            "APP_ENV": " Production ",
            "DATABASE_URL": "postgresql://paysplit:secret@db.example/paysplit",
            "JWT_SECRET": "a-strong-jwt-secret-value-which-is-long-enough",
            "KYC_ID_PEPPER": "a-different-strong-pepper-value-long-enough",
            "DEMO_MODE": "false",
        }
        values.update(overrides)
        return values

    def test_production_requires_explicit_database_url(self):
        values = self.production_env()
        del values["DATABASE_URL"]
        with self.assertRaisesRegex(RuntimeError, "DATABASE_URL"):
            validate_environment(values)

    def test_production_rejects_sqlite(self):
        with self.assertRaisesRegex(RuntimeError, "PostgreSQL"):
            validate_environment(self.production_env(DATABASE_URL="sqlite:///./paysplit.db"))

    def test_production_rejects_demo_mode(self):
        with self.assertRaisesRegex(RuntimeError, "DEMO_MODE"):
            validate_environment(self.production_env(DEMO_MODE=" YES "))

    def test_development_keeps_sqlite_fallback_and_demo_behavior(self):
        values = {"APP_ENV": " Development ", "DEMO_MODE": "true"}
        self.assertEqual(app_env(values), "development")
        self.assertEqual(configured_database_url(values), "sqlite:///./paysplit.db")
        validate_environment(values)

    def test_production_postgres_url_uses_psycopg_three(self):
        values = self.production_env()
        validate_environment(values)
        self.assertEqual(configured_database_url(values),
                         "postgresql+psycopg://paysplit:secret@db.example/paysplit")

    def test_production_rejects_weak_or_placeholder_secrets_without_echoing_them(self):
        for name, value in (("JWT_SECRET", "replace-with-a-random-secret-at-least-32-characters"),
                            ("KYC_ID_PEPPER", "short")):
            with self.subTest(name=name):
                with self.assertRaises(RuntimeError) as raised:
                    validate_environment(self.production_env(**{name: value}))
                self.assertNotIn(value, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
