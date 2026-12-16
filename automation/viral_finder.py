"""Automated Instagram Reels viral-outlier finder using Apify and Supabase.

Implements the viral-finder-setup workflow without external dependencies so it
can run cleanly in GitHub Actions or locally via Python 3.12+.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

APIFY_ACTOR = "apify~instagram-reel-scraper"
APIFY_BASE = "https://api.apify.com/v2"
SUPABASE_API_BASE = "https://api.supabase.com/v1"

CTA_PREFIXES = ("dm ", "comment ", "link in bio")


def clean_handles(raw_handles: list[str], max_handles: int = 15) -> list[str]:
    """Normalize Instagram handles/URLs, deduplicate, and cap at max_handles."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_handles:
        h = item.strip()
        if not h:
            continue
        h = re.sub(r"^https?://(www\.)?instagram\.com/", "", h, flags=re.I)
        h = h.split("?", 1)[0].strip("/").lstrip("@").lower()
        if h and h not in seen:
            seen.add(h)
            cleaned.append(h)
        if len(cleaned) >= max_handles:
            break
    return cleaned


def extract_hook(caption: str | None) -> str:
    """Return the first meaningful non-CTA line of a caption (max 140 chars)."""
    if not caption:
        return ""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in caption.splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return ""

    for idx, line in enumerate(lines):
        low = line.lower()
        is_cta = any(low.startswith(prefix) for prefix in CTA_PREFIXES)
        if not is_cta:
            return line[:140]
        if idx + 1 < len(lines):
            continue
        return line[:140]
    return ""


def _handle_from_input_url(input_url: str) -> str:
    """Extract lowercase handle from Apify's inputUrl."""
    path = urllib.parse.urlparse(input_url).path.strip("/")
    return path.split("/")[-1].lstrip("@").lower() if path else ""


def group_dataset_items(
    items: list[dict[str, Any]],
    requested_handles: list[str],
) -> tuple[dict[str, list[list[Any]]], dict[str, str]]:
    """Group Apify Reel items into load_reels JSON and extract caption hooks."""
    grouped: dict[str, list[list[Any]]] = {h: [] for h in requested_handles}
    hooks: dict[str, str] = {}

    for item in items:
        short_code = (item.get("shortCode") or "").strip()
        if not short_code:
            continue
        handle = _handle_from_input_url(item.get("inputUrl") or "")
        if not handle or handle not in grouped:
            continue
        views = int(item.get("videoPlayCount") or 0)
        posted_at = str(item.get("timestamp") or "")[:10]
        grouped[handle].append([short_code, views, posted_at])

        hook = extract_hook(item.get("caption"))
        if hook:
            hooks[short_code] = hook

    return grouped, hooks


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 60,
) -> Any:
    """Execute an HTTP request and decode a JSON response."""
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} for {url}: {err_body}") from exc


class SupabaseClient:
    """Minimal client for Supabase Management API SQL queries."""

    def __init__(
        self,
        project_ref: str,
        access_token: str,
        http_fn: Callable[..., Any] = _http_json,
    ) -> None:
        self.project_ref = project_ref
        self.access_token = access_token
        self.http_fn = http_fn

    def execute_sql(self, query: str) -> list[dict[str, Any]]:
        url = f"{SUPABASE_API_BASE}/projects/{self.project_ref}/database/query"
        headers = {"Authorization": f"Bearer {self.access_token}"}
        result = self.http_fn(url, method="POST", payload={"query": query}, headers=headers)
        return result if isinstance(result, list) else []


class ApifyClient:
    """Minimal client for Apify Instagram Reel Scraper."""

    def __init__(
        self,
        token: str,
        http_fn: Callable[..., Any] = _http_json,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.token = token
        self.http_fn = http_fn
        self.sleep_fn = sleep_fn

    def scrape_reels(
        self,
        handles: list[str],
        results_limit: int = 12,
        max_total_charge_usd: float = 1.0,
    ) -> tuple[list[dict[str, Any]], float | None]:
        run_url = (
            f"{APIFY_BASE}/acts/{APIFY_ACTOR}/runs"
            f"?token={urllib.parse.quote(self.token)}"
            f"&maxTotalChargeUsd={max_total_charge_usd}"
            f"&waitForFinish=45"
        )
        run_input = {
            "username": handles,
            "resultsLimit": results_limit,
            "skipPinnedPosts": True,
            "skipTrialReels": True,
            "includeSharesCount": False,
            "includeTranscript": False,
            "includeDownloadedVideo": False,
        }
        run_resp = self.http_fn(run_url, method="POST", payload=run_input)
        run_data = run_resp.get("data", run_resp)
        run_id = run_data["id"]
        status = run_data.get("status")

        while status not in {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}:
            self.sleep_fn(5)
            poll_url = (
                f"{APIFY_BASE}/actor-runs/{run_id}"
                f"?token={urllib.parse.quote(self.token)}&waitForFinish=45"
            )
            poll_resp = self.http_fn(poll_url, method="GET")
            run_data = poll_resp.get("data", poll_resp)
            status = run_data.get("status")

        if status != "SUCCEEDED":
            raise RuntimeError(f"Apify run {run_id} ended with status {status}")

        dataset_id = run_data["defaultDatasetId"]
        usage_usd = run_data.get("usageTotalUsd")

        items: list[dict[str, Any]] = []
        offset = 0
        limit = 200
        fields = "inputUrl,shortCode,videoPlayCount,timestamp,caption"
        while True:
            ds_url = (
                f"{APIFY_BASE}/datasets/{dataset_id}/items"
                f"?token={urllib.parse.quote(self.token)}"
                f"&clean=true&fields={urllib.parse.quote(fields)}"
                f"&limit={limit}&offset={offset}"
            )
            page = self.http_fn(ds_url, method="GET") or []
            items.extend(page)
            if len(page) < limit:
                break
            offset += limit

        return items, usage_usd


def format_markdown_report(
    outliers: list[dict[str, Any]],
    total_reels: int,
    account_count: int,
    usage_usd: float | None = None,
    lowered_bar: bool = False,
) -> str:
    """Format ranked outliers into a Markdown report."""
    lines = [
        f"Done. **{total_reels} Reels** from **{account_count} accounts** in Supabase. Top outliers:",
        "",
        "| # | Account | Views | × median | Hook | Link |",
        "|---:|---|---:|---:|---|---|",
    ]
    for idx, row in enumerate(outliers, start=1):
        prefix = "NEW " if row.get("is_new") else ""
        account = f"{prefix}@{row['handle']}"
        views = f"{int(row['views']):,}"
        multiple = f"{float(row['multiple']):.1f}×"
        hook = (row.get("hook") or "(open the Reel)").replace("|", "\\|")
        url = row["url"]
        lines.append(f"| {idx} | {account} | {views} | {multiple} | {hook} | [open]({url}) |")

    if lowered_bar:
        lines.extend(["", "_Note: fewer than 3 Reels reached 2.0×, so the threshold was lowered to 1.5×._"])
    if usage_usd is not None:
        lines.extend(["", f"_Apify credit used: ${float(usage_usd):.2f}_"])
    return "\n".join(lines)


def _dollar_quote(text: str) -> str:
    """Wrap text in a collision-free PostgreSQL dollar-quoted string."""
    tag = "vf"
    while f"${tag}$" in text:
        tag += "x"
    return f"${tag}${text}${tag}$"


def run_pipeline(
    supabase: SupabaseClient,
    apify: ApifyClient,
    handles: list[str] | None = None,
    niche: str | None = None,
    results_limit: int = 12,
    init_schema: bool = False,
    schema_path: Path | None = None,
) -> str:
    """Execute the full viral-finder scrape, load, rank, and report pipeline."""
    if init_schema:
        sql_file = schema_path or (Path(__file__).parent / "schema.sql")
        supabase.execute_sql(sql_file.read_text(encoding="utf-8"))

    target_handles = clean_handles(handles or [])
    if not target_handles:
        rows = supabase.execute_sql(
            "select handle from viral_finder.accounts where active order by handle;"
        )
        target_handles = [r["handle"] for r in rows if r.get("handle")]

    if not target_handles:
        raise ValueError("No handles provided and no active accounts found in viral_finder.accounts.")

    items, usage_usd = apify.scrape_reels(target_handles, results_limit=results_limit)
    grouped, hooks = group_dataset_items(items, target_handles)

    niche_sql = f"{_dollar_quote(niche)}" if niche else "null"
    payload_sql = _dollar_quote(json.dumps(grouped))
    supabase.execute_sql(
        f"select * from viral_finder.load_reels({payload_sql}::jsonb, {niche_sql});"
    )

    outliers = supabase.execute_sql("select * from viral_finder.top_outliers(10, 2, 2);")
    lowered_bar = False
    if len(outliers) < 3:
        outliers = supabase.execute_sql("select * from viral_finder.top_outliers(10, 1.5, 2);")
        lowered_bar = True

    top_codes = {row["shortcode"] for row in outliers if row.get("shortcode")}
    top_hooks = {code: text for code, text in hooks.items() if code in top_codes}
    if top_hooks:
        hooks_sql = _dollar_quote(json.dumps(top_hooks))
        supabase.execute_sql(f"select viral_finder.set_hooks({hooks_sql}::jsonb);")
        for row in outliers:
            if not row.get("hook") and row.get("shortcode") in top_hooks:
                row["hook"] = top_hooks[row["shortcode"]]

    total_reels = sum(len(v) for v in grouped.values())
    return format_markdown_report(
        outliers=outliers,
        total_reels=total_reels,
        account_count=len(target_handles),
        usage_usd=usage_usd,
        lowered_bar=lowered_bar,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run viral-finder Apify -> Supabase pipeline.")
    parser.add_argument("--handles", help="Comma-separated Instagram handles (for setup).")
    parser.add_argument("--niche", default=None, help="One-line niche description.")
    parser.add_argument("--limit", type=int, default=12, help="Reels per account (24 setup, 12 refresh).")
    parser.add_argument("--init-schema", action="store_true", help="Apply schema.sql before running.")
    args = parser.parse_args(argv)

    apify_token = os.environ.get("APIFY_TOKEN", "").strip()
    sb_token = os.environ.get("SUPABASE_ACCESS_TOKEN", "").strip()
    sb_ref = os.environ.get("SUPABASE_PROJECT_REF", "").strip()

    missing = [
        name
        for name, val in [
            ("APIFY_TOKEN", apify_token),
            ("SUPABASE_ACCESS_TOKEN", sb_token),
            ("SUPABASE_PROJECT_REF", sb_ref),
        ]
        if not val
    ]
    if missing:
        print(f"Missing required environment variables: {', '.join(missing)}", file=sys.stderr)
        return 1

    raw_handles = args.handles or os.environ.get("HANDLES", "")
    handles = [h for h in raw_handles.split(",") if h.strip()] if raw_handles else None

    report = run_pipeline(
        supabase=SupabaseClient(sb_ref, sb_token),
        apify=ApifyClient(apify_token),
        handles=handles,
        niche=args.niche or os.environ.get("NICHE") or None,
        results_limit=args.limit,
        init_schema=args.init_schema,
    )
    print(report)

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write(report + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
