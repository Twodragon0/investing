#!/usr/bin/env python3
"""Collect Korean real-estate news and generate a daily digest post."""

import os
import sys
import time
from collections import Counter
from typing import Any, Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common.base_collector import BaseCollector
from common.collector_config import get_collector_config
from common.dedup import deduplicate_by_url
from common.markdown_utils import markdown_table
from common.post_generator import build_dated_permalink
from common.rss_fetcher import fetch_rss_feeds_concurrent
from common.translator import get_display_title

_REALESTATE_CFG = get_collector_config("realestate")
_DEFAULT_INCLUDE_KEYWORDS = frozenset(
    {
        "부동산",
        "아파트",
        "주택",
        "전세",
        "월세",
        "매매",
        "분양",
        "청약",
        "재건축",
        "재개발",
        "리츠",
        "reit",
        "금리",
        "주담대",
    }
)


def build_realestate_feeds() -> List[Tuple[str, str, List[str]]]:
    """Build RSS feed list from collectors.yml realestate.urls."""
    urls = _REALESTATE_CFG.get("urls", {})
    source_names = _REALESTATE_CFG.get("sources", {})
    if not isinstance(urls, dict):
        return []
    if not isinstance(source_names, dict):
        source_names = {}

    feeds: List[Tuple[str, str, List[str]]] = []
    for key, url in urls.items():
        if not isinstance(url, str) or not url:
            continue
        source = source_names.get(key) or key.replace("_", " ")
        feeds.append((url, source, ["real-estate", "korean"]))
    return feeds


def is_realestate_item(item: Dict[str, Any], include_keywords: frozenset[str]) -> bool:
    """Return True if title/description contains any real-estate keyword."""
    title = str(item.get("title", "")).lower()
    description = str(item.get("description_ko") or item.get("description", "")).lower()
    text = f"{title} {description}"
    return any(keyword.lower() in text for keyword in include_keywords)


def filter_realestate_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Filter out non-real-estate noise items."""
    kw_cfg = _REALESTATE_CFG.get("keywords", {})
    include_list = kw_cfg.get("include", []) if isinstance(kw_cfg, dict) else []
    include_keywords = (
        frozenset(include_list) if isinstance(include_list, list) and include_list else _DEFAULT_INCLUDE_KEYWORDS
    )
    return [item for item in items if is_realestate_item(item, include_keywords)]


def format_digest_rows(items: List[Dict[str, Any]], limit: int = 18) -> List[str]:
    """Format digest rows as markdown table row strings."""
    rows: List[str] = []
    for index, item in enumerate(items[:limit], start=1):
        title = get_display_title(item).strip() or str(item.get("title", "")).strip()
        if not title:
            continue
        source = str(item.get("source", "unknown")).strip() or "unknown"
        link = str(item.get("link", "")).strip()
        title_cell = f"[**{title}**]({link})" if link else f"**{title}**"
        rows.append(f"| {index} | {title_cell} | {source} |")
    return rows


class RealEstateCollector(BaseCollector):
    """부동산 뉴스 데일리 다이제스트 수집기."""

    name = "realestate"
    category = "real-estate"
    state_file = "realestate_seen.json"

    def fetch(self) -> List[Dict[str, Any]]:
        return fetch_rss_feeds_concurrent(build_realestate_feeds())

    def process(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return deduplicate_by_url(filter_realestate_items(items))

    def build_content(self, items: List[Dict[str, Any]]) -> str:
        return ""

    def run(self) -> None:
        self.logger.info("=== Starting real-estate news collection ===")
        self._started_at = time.monotonic()

        post_title = f"부동산 시장 데일리 브리핑 - {self.today}"
        if self.is_duplicate_exact(post_title, "consolidated"):
            self.logger.info("Real-estate digest already exists, skipping")
            self.save_state()
            self.log_summary([])
            return

        items = self.process(self.fetch())
        if not items:
            self.logger.info("No real-estate items collected")
            self.save_state()
            self.log_summary([])
            return

        max_rows = int(_REALESTATE_CFG.get("limits", {}).get("max_rows", 18))
        rows = format_digest_rows(items, limit=max_rows)
        if not rows:
            self.logger.info("No rows available after formatting")
            self.save_state()
            self.log_summary(items)
            return

        source_counter = Counter(item.get("source", "unknown") for item in items)

        image_path = ""
        try:
            from common.image_generator import generate_news_summary_card

            source_data = [{"name": name, "count": count} for name, count in source_counter.most_common(6)]
            image_path = (
                generate_news_summary_card(
                    source_data,
                    self.today,
                    filename=f"news-summary-real-estate-{self.today}.png",
                )
                or ""
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Real-estate summary image failed: %s", exc)

        lead = rows[0].split("](", 1)[0].replace("| 1 | [**", "").replace("**", "")
        content_lines = [
            f"**{self.today}** 기준 부동산 관련 주요 뉴스 **{len(rows)}건**을 정리했습니다.",
            "",
            "## 핵심 요약",
            f"- 수집 건수: **{len(items)}건**",
            f"- 대표 출처: {', '.join(name for name, _ in source_counter.most_common(3))}",
            f"- 오늘의 헤드라인: **{lead}**",
            "",
            "## 오늘의 부동산 뉴스",
            markdown_table(
                ["#", "제목", "출처"],
                [
                    (
                        idx + 1,
                        (
                            f"[**{(get_display_title(item).strip() or item.get('title', '')).strip()}**]({item.get('link', '').strip()})"
                        )
                        if str(item.get("link", "")).strip()
                        else f"**{(get_display_title(item).strip() or item.get('title', '')).strip()}**",
                        str(item.get("source", "unknown")).strip() or "unknown",
                    )
                    for idx, item in enumerate(items[:max_rows])
                    if (get_display_title(item).strip() or str(item.get("title", "")).strip())
                ],
            ),
            "",
            "> *본 다이제스트는 자동 수집 데이터를 기반으로 작성되며, 투자 조언이 아닙니다.*",
            "",
            '<div class="wm-footer-meta">'
            f"<span>수집 시각: {self.now.strftime('%Y-%m-%d %H:%M')} KST</span>"
            f"<span>소스: {', '.join(name for name, _ in source_counter.most_common(5))}</span>"
            "</div>",
        ]
        content = "\n".join(content_lines)

        description_ko = f"{self.today} 부동산 뉴스 {len(rows)}건 요약. 핵심 이슈: {lead}"
        filepath = self.create_post(
            title=post_title,
            content=content,
            tags=["real-estate", "korea", "daily-digest"],
            source="consolidated",
            image=image_path,
            extra_frontmatter={
                "permalink": build_dated_permalink("real-estate", self.today, "daily-realestate-digest"),
                "description_ko": description_ko[:160],
            },
            slug="daily-realestate-digest",
        )
        if filepath:
            self.mark_seen(post_title, "consolidated")
            self.logger.info("Created real-estate digest post: %s", filepath)

        self.save_state()
        self.log_summary(items)


def main() -> None:
    RealEstateCollector().run()


if __name__ == "__main__":
    main()
