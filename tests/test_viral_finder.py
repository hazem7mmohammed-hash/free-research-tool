"""Unit and integration tests for the viral-finder automation and n8n workflow."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "automation"))

import viral_finder as vf  # noqa: E402


class TestHelpers(unittest.TestCase):
    def test_clean_handles_normalizes_dedupes_and_caps(self) -> None:
        raw = [
            "@CurtisHigh",
            "https://www.instagram.com/tyler.hupka/?igsh=123",
            "curtishigh",
            "https://instagram.com/clutchceo/",
            "",
        ] + [f"user{i}" for i in range(20)]
        cleaned = vf.clean_handles(raw)
        self.assertEqual(len(cleaned), 15)
        self.assertEqual(cleaned[:3], ["curtishigh", "tyler.hupka", "clutchceo"])

    def test_extract_hook_skips_cta_first_line(self) -> None:
        caption = "DM 'CLUTCH' to get started!\nThis simple morning habit doubled my energy.\nMore details."
        self.assertEqual(vf.extract_hook(caption), "This simple morning habit doubled my energy.")

    def test_extract_hook_falls_back_when_only_cta_and_truncates(self) -> None:
        self.assertEqual(vf.extract_hook("Link in bio for the guide"), "Link in bio for the guide")
        long_line = "A" * 200
        self.assertEqual(len(vf.extract_hook(long_line)), 140)
        self.assertEqual(vf.extract_hook(None), "")

    def test_group_dataset_items_includes_empty_handles(self) -> None:
        items = [
            {
                "inputUrl": "https://www.instagram.com/curtishigh/",
                "shortCode": "DgdfrCOo-cp",
                "videoPlayCount": 222150,
                "timestamp": "2026-12-01T12:00:00.000Z",
                "caption": "Station bench marks at Hyrox!!",
            },
            {
                "inputUrl": "https://www.instagram.com/curtishigh/",
                "shortCode": "",
                "videoPlayCount": 100,
                "timestamp": "2026-12-02T00:00:00.000Z",
            },
        ]
        grouped, hooks = vf.group_dataset_items(items, ["curtishigh", "private_acc"])
        self.assertEqual(grouped["curtishigh"], [["DgdfrCOo-cp", 222150, "2026-12-01"]])
        self.assertEqual(grouped["private_acc"], [])
        self.assertEqual(hooks, {"DgdfrCOo-cp": "Station bench marks at Hyrox!!"})


class TestPipelineIntegration(unittest.TestCase):
    def test_run_pipeline_with_mocked_apify_and_supabase(self) -> None:
        apify_calls: list[tuple[str, str, dict | None]] = []
        sql_queries: list[str] = []

        def mock_apify_http(url: str, method: str = "GET", payload=None, headers=None, timeout=60):
            apify_calls.append((method, url, payload))
            if method == "POST" and "/runs" in url:
                return {"data": {"id": "run_123", "status": "RUNNING"}}
            if method == "GET" and "/actor-runs/run_123" in url:
                return {
                    "data": {
                        "id": "run_123",
                        "status": "SUCCEEDED",
                        "defaultDatasetId": "ds_456",
                        "usageTotalUsd": 0.42,
                    }
                }
            if method == "GET" and "/datasets/ds_456/items" in url:
                return [
                    {
                        "inputUrl": "https://www.instagram.com/curtishigh/",
                        "shortCode": "DgdfrCOo-cp",
                        "videoPlayCount": 222150,
                        "timestamp": "2026-12-01T10:00:00.000Z",
                        "caption": "Station bench marks at Hyrox!!",
                    },
                    {
                        "inputUrl": "https://www.instagram.com/tyler.hupka/",
                        "shortCode": "DgqhnXpSyZm",
                        "videoPlayCount": 865380,
                        "timestamp": "2026-12-02T10:00:00.000Z",
                        "caption": "Does he know ball??",
                    },
                ]
            raise AssertionError(f"Unexpected Apify call: {method} {url}")

        def mock_sb_http(url: str, method: str = "GET", payload=None, headers=None, timeout=60):
            query = payload["query"]
            sql_queries.append(query)
            if "from viral_finder.accounts" in query:
                return [{"handle": "curtishigh"}, {"handle": "tyler.hupka"}]
            if "top_outliers(10, 2, 2)" in query:
                # Return < 3 rows to verify 1.5x fallback
                return [
                    {
                        "handle": "curtishigh",
                        "views": 222150,
                        "median_views": 1573,
                        "multiple": 141.2,
                        "url": "https://www.instagram.com/reel/DgdfrCOo-cp/",
                        "shortcode": "DgdfrCOo-cp",
                        "posted_at": "2026-12-01",
                        "hook": None,
                        "is_new": True,
                    }
                ]
            if "top_outliers(10, 1.5, 2)" in query:
                return [
                    {
                        "handle": "curtishigh",
                        "views": 222150,
                        "median_views": 1573,
                        "multiple": 141.2,
                        "url": "https://www.instagram.com/reel/DgdfrCOo-cp/",
                        "shortcode": "DgdfrCOo-cp",
                        "posted_at": "2026-12-01",
                        "hook": None,
                        "is_new": True,
                    },
                    {
                        "handle": "tyler.hupka",
                        "views": 865380,
                        "median_views": 6235,
                        "multiple": 138.8,
                        "url": "https://www.instagram.com/reel/DgqhnXpSyZm/",
                        "shortcode": "DgqhnXpSyZm",
                        "posted_at": "2026-12-02",
                        "hook": None,
                        "is_new": False,
                    },
                ]
            return []

        report = vf.run_pipeline(
            supabase=vf.SupabaseClient("proj_ref", "sb_tok", http_fn=mock_sb_http),
            apify=vf.ApifyClient("apify_tok", http_fn=mock_apify_http, sleep_fn=lambda _: None),
            results_limit=12,
        )

        # Verify Apify cost cap & disabled paid add-ons
        post_method, post_url, post_payload = apify_calls[0]
        self.assertEqual(post_method, "POST")
        self.assertIn("maxTotalChargeUsd=1.0", post_url)
        self.assertFalse(post_payload["includeTranscript"])
        self.assertFalse(post_payload["includeSharesCount"])
        self.assertFalse(post_payload["includeDownloadedVideo"])

        # Verify SQL sequence (accounts -> load_reels -> top_outliers 2x -> fallback 1.5x -> set_hooks)
        self.assertTrue(any("load_reels" in q for q in sql_queries))
        self.assertTrue(any("top_outliers(10, 1.5, 2)" in q for q in sql_queries))
        self.assertTrue(any("set_hooks" in q for q in sql_queries))

        # Verify Markdown report
        self.assertIn("NEW @curtishigh", report)
        self.assertIn("222,150", report)
        self.assertIn("141.2×", report)
        self.assertIn("Station bench marks at Hyrox!!", report)
        self.assertIn("Apify credit used: $0.42", report)
        self.assertIn("threshold was lowered to 1.5×", report)


class TestArtifactsValid(unittest.TestCase):
    def test_n8n_workflow_json_structure(self) -> None:
        wf = json.loads((ROOT / "automation" / "n8n-viral-finder.json").read_text(encoding="utf-8"))
        node_names = {n["name"] for n in wf["nodes"]}
        self.assertIn("Run Apify Reel Scraper", node_names)
        self.assertIn("Load & Rank in Supabase", node_names)

        for src, outputs in wf["connections"].items():
            self.assertIn(src, node_names)
            for branch in outputs.get("main", []):
                for target in branch:
                    self.assertIn(target["node"], node_names)

        apify_node = next(n for n in wf["nodes"] if n["name"] == "Run Apify Reel Scraper")
        self.assertIn("maxTotalChargeUsd=1", apify_node["parameters"]["url"])

    def test_github_workflow_exists_and_references_script(self) -> None:
        yml = (ROOT / ".github" / "workflows" / "viral-finder.yml").read_text(encoding="utf-8")
        self.assertIn("automation/viral_finder.py", yml)
        self.assertIn("APIFY_TOKEN", yml)
        self.assertIn("SUPABASE_ACCESS_TOKEN", yml)
        self.assertIn("SUPABASE_PROJECT_REF", yml)


if __name__ == "__main__":
    unittest.main(verbosity=2)
