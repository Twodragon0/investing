"""Tests for collect_realestate collector."""

import importlib
import os
import sys

SCRIPTS_DIR = os.path.join(os.path.dirname(__file__), "..", "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)


def test_realestate_config_section_exists():
    """collectors.yml has realestate section with urls and queries."""
    from common.collector_config import get_collector_config

    cfg = get_collector_config("realestate")
    assert isinstance(cfg, dict)
    assert isinstance(cfg.get("urls"), dict)
    assert "google_news_realestate_general" in cfg.get("urls", {})


def test_build_realestate_feeds_from_config():
    """Feed list is built from collectors.yml entries (no hard-coded feed set)."""
    mod = importlib.import_module("collect_realestate")
    feeds = mod.build_realestate_feeds()

    assert isinstance(feeds, list)
    assert len(feeds) >= 6
    assert all(len(feed) == 3 for feed in feeds)
    assert any("Google News" in feed[1] for feed in feeds)


def test_filter_realestate_items_only_keeps_relevant():
    """Keep real-estate related items and remove irrelevant noise."""
    mod = importlib.import_module("collect_realestate")
    items = [
        {
            "title": "서울 아파트 매매가 3주 연속 상승",
            "description": "전세 시장도 회복 흐름",
            "link": "https://example.com/re-1",
        },
        {
            "title": "프로야구 우승팀 확정",
            "description": "야구 포스트시즌 결과",
            "link": "https://example.com/sports-1",
        },
    ]

    filtered = mod.filter_realestate_items(items)
    assert len(filtered) == 1
    assert "아파트" in filtered[0]["title"]


def test_format_digest_rows_outputs_markdown_rows():
    """Formatting builds markdown table rows with links and sources."""
    mod = importlib.import_module("collect_realestate")
    items = [
        {
            "title": "전세 시장 안정화 신호",
            "link": "https://example.com/re-2",
            "source": "Google News 부동산",
        },
        {
            "title": "리츠 시장 배당 수익률 점검",
            "link": "",
            "source": "서울경제 부동산",
        },
    ]

    rows = mod.format_digest_rows(items, limit=5)
    assert len(rows) == 2
    assert "[**전세 시장 안정화 신호**](https://example.com/re-2)" in rows[0]
    assert "**리츠 시장 배당 수익률 점검**" in rows[1]
