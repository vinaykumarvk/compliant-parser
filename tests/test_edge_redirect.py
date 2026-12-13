"""ADR-006 D-P2-5 for IQW: UI requests that bypass the edge are redirected to <PLATFORM_EDGE_ORIGIN>/iqw/."""
import os
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from edge_redirect import EdgeRedirectMiddleware

EDGE = "https://police-case-history.example"


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(EdgeRedirectMiddleware)

    @app.get("/")
    @app.get("/iqw/")
    def ui():
        return {"ui": True}

    @app.get("/api/v1/cases/")
    def cases():
        return {"api": True}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/ready")
    def ready():
        return {"status": "ok"}

    return TestClient(app)


class EdgeRedirectTest(unittest.TestCase):
    def test_without_edge_origin_nothing_changes(self):
        with mock.patch.dict(os.environ, {"PLATFORM_EDGE_ORIGIN": ""}):
            r = _client().get("/", follow_redirects=False)
        self.assertEqual(r.status_code, 200)

    def test_old_host_ui_request_redirects_to_the_mount(self):
        with mock.patch.dict(os.environ, {"PLATFORM_EDGE_ORIGIN": EDGE + "/"}):
            c = _client()
            for path in ("/", "/iqw/", "/static/app.js", "/sso"):
                r = c.get(path, follow_redirects=False)
                self.assertEqual(r.status_code, 301, path)
                self.assertEqual(r.headers["location"], f"{EDGE}/iqw/", path)

    def test_edge_requests_are_served(self):
        with mock.patch.dict(os.environ, {"PLATFORM_EDGE_ORIGIN": EDGE}):
            r = _client().get("/iqw/", headers={"X-Platform-Edge": "1"}, follow_redirects=False)
        self.assertEqual(r.status_code, 200)

    def test_api_and_probes_are_never_redirected(self):
        with mock.patch.dict(os.environ, {"PLATFORM_EDGE_ORIGIN": EDGE}):
            c = _client()
            for path in ("/api/v1/cases/", "/health", "/ready"):
                self.assertEqual(c.get(path, follow_redirects=False).status_code, 200, path)


if __name__ == "__main__":
    unittest.main()
