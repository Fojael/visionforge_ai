from django.db import connection
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient


class HealthEndpointTests(SimpleTestCase):
    def setUp(self):
        self.client = APIClient()

    def test_health_endpoint_returns_ok(self):
        response = self.client.get("/api/v1/health/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_health_endpoint_rejects_post(self):
        response = self.client.post("/api/v1/health/")

        self.assertEqual(response.status_code, 405)


class DatabaseConnectivityTests(TestCase):
    def test_database_executes_read_only_query(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            result = cursor.fetchone()[0]

        self.assertEqual(result, 1)
