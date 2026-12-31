import importlib.util
import os
import unittest
from pathlib import Path

SERVER_PATH = Path(__file__).with_name("server.py")
os.environ.setdefault("PRIMARY_URL", "http://primary.test/v1")
os.environ.setdefault("SECONDARY_URL", "http://secondary.test/v1")
os.environ.setdefault("PORT", "8191")

spec = importlib.util.spec_from_file_location("solver_failover_server", SERVER_PATH)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


class AdaptiveRoutingTests(unittest.TestCase):
    def setUp(self):
        server.host_backend_pref.clear()
        server.MAX_HOST_CACHE = 100

    def test_new_host_starts_with_primary(self):
        self.assertEqual(server.backend_order("kickasstorrents.to"), ("primary", "secondary"))

    def test_successful_secondary_preference_applies_only_to_same_host(self):
        server.remember_backend("kickasstorrents.to", "secondary")
        self.assertEqual(server.backend_order("kickasstorrents.to"), ("secondary", "primary"))
        self.assertEqual(server.backend_order("other-indexer.example"), ("primary", "secondary"))

    def test_successful_primary_changes_preference_back(self):
        server.remember_backend("kickasstorrents.to", "secondary")
        server.remember_backend("kickasstorrents.to", "primary")
        self.assertEqual(server.backend_order("kickasstorrents.to"), ("primary", "secondary"))

    def test_cache_evicts_oldest_host_at_limit(self):
        server.MAX_HOST_CACHE = 2
        server.remember_backend("one.example", "secondary")
        server.remember_backend("two.example", "secondary")
        server.remember_backend("three.example", "secondary")
        self.assertLessEqual(len(server.host_backend_pref), 2)
        self.assertEqual(server.backend_order("one.example"), ("primary", "secondary"))
        self.assertEqual(server.backend_order("three.example"), ("secondary", "primary"))

    def test_timeout_is_capped_at_per_backend_limit(self):
        self.assertEqual(server.timeout_for({"maxTimeout": 180000}, 90), 90)
        self.assertEqual(server.timeout_for({"maxTimeout": 45000}, 90), 50)
        self.assertEqual(server.timeout_for({}, 90), 90)

    def test_backend_payload_timeout_is_capped(self):
        body = server.backend_body({"cmd": "request.get", "maxTimeout": 180000}, 90)
        self.assertEqual(__import__("json").loads(body)["maxTimeout"], 90000)

    def test_outgoing_content_length_is_recomputed(self):
        headers = {"Content-Type": "application/json", "Content-Length": "69"}
        body, outgoing = server.prepare_backend_request(
            {"cmd": "request.get", "maxTimeout": 180000}, headers, 90
        )
        self.assertEqual(__import__("json").loads(body)["maxTimeout"], 90000)
        self.assertEqual(headers["Content-Length"], "69")
        self.assertNotIn("content-length", {k.lower() for k in outgoing})
        self.assertEqual(outgoing["Content-Type"], "application/json")

    def test_success_does_not_require_cookies(self):
        self.assertTrue(server.is_successful_response(200, {"status": "ok"}))


if __name__ == "__main__":
    unittest.main()
