"""End-to-end tests covering CLI demo/degraded, HTTP dispatch, live server, and cross-module state propagation."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from rx_synonym_router.api import RouterAppContext, dispatch, make_http_server
from rx_synonym_router.cli import main as cli_main

SAMPLE_V2 = Path(__file__).resolve().parents[1] / "sample_data" / "lexicon_v2_canary.json"
SAMPLE_OVERLAP = Path(__file__).resolve().parents[1] / "sample_data" / "lexicon_v2_overlap_conflict.json"


class TestEndToEndRouter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_e2e_router_")
        self.db_path = Path(self._tmp.name) / "e2e.db"
        self.manifest_dir = Path(self._tmp.name) / "manifests"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_demo_exits_zero_with_valid_json(self) -> None:
        """CLI `demo` command runs normal queries, canary v2, rollback reconciliation, and exits 0."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["journal_mode"], "wal")
        self.assertEqual(payload["normal_rewrite_count"], 6)
        self.assertTrue(payload["audit_chain"]["verified"])

    def test_cli_degraded_exits_zero_with_trap_verifications(self) -> None:
        """CLI `degraded` command validates overlap guard, NFKC spans, repeat pruning, embargo, and OOD deferral."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["overlap_guard"]["rejected"])
        self.assertEqual(payload["degraded_case_count"], 6)
        by_req = {item["request_id"]: item for item in payload["outcomes"]}
        self.assertEqual(by_req["req-deg-003"]["compliance_action"], "BLOCK_CONTRABAND")
        self.assertEqual(by_req["req-deg-005"]["compliance_action"], "DEFER_OOD_REVIEW")
        self.assertTrue(payload["audit_chain"]["verified"])

    def test_http_dispatch_publish_overlap_rewrite_rollback_and_audit(self) -> None:
        """HTTP dispatch covers /healthz, /routes, /api/lexicon/publish, /api/rewrite, /api/lexicon/rollback, /api/audit."""
        ctx = RouterAppContext(self.db_path, manifest_dir=self.manifest_dir)

        s_health, b_health = dispatch("GET", "/healthz", None, None, ctx)
        self.assertEqual(s_health, 200)
        self.assertEqual(b_health["journal_mode"], "wal")

        s_routes, b_routes = dispatch("GET", "/routes", None, None, ctx)
        self.assertEqual(s_routes, 200)
        self.assertEqual(len(b_routes["routes"]), 6)

        # Publish valid canary v2 -> 201 Created
        v2_data = json.loads(SAMPLE_V2.read_text(encoding="utf-8"))
        s_pub, b_pub = dispatch("POST", "/api/lexicon/publish", v2_data, None, ctx)
        self.assertEqual(s_pub, 201)
        self.assertEqual(b_pub["status"], "published")

        # Publish overlapping conflict -> 409 Conflict
        overlap_data = json.loads(SAMPLE_OVERLAP.read_text(encoding="utf-8"))
        s_bad, b_bad = dispatch("POST", "/api/lexicon/publish", overlap_data, None, ctx)
        self.assertEqual(s_bad, 409)
        self.assertEqual(b_bad["error"], "LEXICON_WINDOW_OVERLAP")

        # Rewrite under canary v2 -> sees canary alias '必理通'
        canary_uid = next(f"u-{i}" for i in range(200) if ctx.orchestrator.lexicon.preview_user_bucket("app_search", f"u-{i}") < 50)
        s_rw, b_rw = dispatch(
            "POST",
            "/api/rewrite",
            {
                "query": "必理通 500mg",
                "user_id": canary_uid,
                "channel": "app_search",
                "evaluated_at": "2026-12-18T12:00:00Z",
            },
            None,
            ctx,
        )
        self.assertEqual(s_rw, 200)
        self.assertEqual(b_rw["lexicon"]["version_id"], "lex-2026.12.15-v2-canary")
        self.assertIn("对乙酰氨基酚", b_rw["expansion"]["all_expanded_terms"])

        # Rollback channel to baseline v1 -> invalidates cache and reconciles receipt delta
        s_rb, b_rb = dispatch(
            "POST",
            "/api/lexicon/rollback",
            {
                "channel": "app_search",
                "target_version_id": "lex-2026.12.01-v1",
                "reason": "e2e rollback verification",
                "extend_effective_to": "2026-12-31T00:00:00Z",
                "replay_timestamp": "2026-12-18T12:00:00Z",
            },
            None,
            ctx,
        )
        self.assertEqual(s_rb, 200)
        self.assertEqual(b_rb["reconciliation"]["delta_count"], 1)

        # Query audit endpoint
        s_aud, b_aud = dispatch("GET", "/api/audit", None, {"limit": ["10"]}, ctx)
        self.assertEqual(s_aud, 200)
        self.assertTrue(b_aud["chain_verified"])
        self.assertEqual(b_aud["returned"], 1)

    def test_cross_module_version_propagation_and_rollback_invalidation(self) -> None:
        """State change in lexicon_release propagates through generic_expander, rx_compliance_gate, and audit_log."""
        ctx = RouterAppContext(self.db_path, manifest_dir=self.manifest_dir)
        v2_data = json.loads(SAMPLE_V2.read_text(encoding="utf-8"))
        dispatch("POST", "/api/lexicon/publish", v2_data, None, ctx)
        canary_uid = next(f"u-{i}" for i in range(200) if ctx.orchestrator.lexicon.preview_user_bucket("app_search", f"u-{i}") < 50)

        # Under canary v2: 右美沙芬 is blocked as Psychotropic-2.
        _, pre = dispatch(
            "POST",
            "/api/rewrite",
            {"query": "右美沙芬 15mg", "user_id": canary_uid, "evaluated_at": "2026-12-18T00:00:00Z"},
            None,
            ctx,
        )
        self.assertEqual(pre["compliance"]["action"], "BLOCK_CONTRABAND")
        self.assertEqual(pre["query_tree"]["status"], "BLOCKED_EMPTY")

        # Roll back to v1 -> cache invalidates and compliance gate immediately reflects v1 rules.
        dispatch(
            "POST",
            "/api/lexicon/rollback",
            {
                "channel": "app_search",
                "target_version_id": "lex-2026.12.01-v1",
                "reason": "revert v2",
                "extend_effective_to": "2026-12-31T00:00:00Z",
            },
            None,
            ctx,
        )
        _, post = dispatch(
            "POST",
            "/api/rewrite",
            {"query": "右美沙芬 15mg", "user_id": canary_uid, "evaluated_at": "2026-12-18T00:00:00Z"},
            None,
            ctx,
        )
        self.assertEqual(post["lexicon"]["version_id"], "lex-2026.12.01-v1")
        self.assertFalse(post["expansion"]["cache_hit"])
        self.assertEqual(post["compliance"]["action"], "DEFER_OOD_REVIEW")

    def test_live_threading_http_server_healthz_and_rewrite(self) -> None:
        """ThreadingHTTPServer serves real HTTP GET /healthz and POST /api/rewrite on an ephemeral port."""
        ctx = RouterAppContext(self.db_path, manifest_dir=self.manifest_dir)
        server = make_http_server("127.0.0.1", 0, ctx)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/rewrite",
                data=json.dumps({"query": "芬必得布洛芬缓释胶囊300mg"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["compliance"]["action"], "ALLOW_OTC")
                self.assertEqual(body["query_tree"]["status"], "REWRITTEN_OTC")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
