"""Shared RSS feed fetcher used by multiple collection scripts."""

import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

import requests
from bs4 import BeautifulSoup

from .config import REQUEST_TIMEOUT, USER_AGENT, get_verify_ssl
from .encoding_guard import force_utf8_if_mislabelled, sanitize_mojibake
from .utils import SOURCE_SUFFIX_RE as _SOURCE_SUFFIX_RE
from .utils import is_private_url_target, parse_date, remove_sponsored_text, sanitize_string, truncate_sentence

logger = logging.getLogger(__name__)

_GOOGLE_NEWS_HOSTS = {"news.google.com"}
_GOOGLE_NEWS_REDIRECT_QUERY_KEYS = ("url", "u", "q")

# Legacy alias retained so existing callers and tests that import
# ``_sanitize_mojibake`` from this module keep working.
_sanitize_mojibake = sanitize_mojibake


def _is_article_url(url: str) -> bool:
    """False for a bare domain — a homepage, not a specific article.

    Google News RSS carries ``<source url="https://www.sedaily.com">서울경제</source>``:
    the attribute names the *publisher*, not the item. Treating it as the
    article URL had two consequences, both measured 2026-08-07:

    * ``summarizer`` writes it as the p0 alert link, so **264 of 909** p0 links
      (29%) sent the reader to a homepage instead of the story.
    * ``enrichment`` prefers it over the Google News link when fetching a
      description, so the homepage's ``og:description`` — the outlet's own
      tagline — became the article summary. That is the source of the site-chrome
      blurbs tracked in ``summary_quality`` (FT/CoinDesk/Fortune self-intros).

    A query string still identifies an item, so it counts as a path.
    """
    parsed = urlparse(url)
    return bool(parsed.path.strip("/") or parsed.query)


def is_safe_url(url: str) -> bool:
    """Validate URL scheme to prevent XSS via javascript:/data: URLs."""
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https", "")
    except Exception:
        return False


def is_private_url(url: str) -> bool:
    return is_private_url_target(url)


def is_http_image_url(url: str) -> bool:
    try:
        parsed = urlparse((url or "").strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def _decode_url_candidate(raw: str, max_rounds: int = 2) -> str:
    """Decode percent-encoded URL candidate safely."""
    candidate = (raw or "").strip()
    for _ in range(max_rounds):
        decoded = unquote(candidate).strip()
        if decoded == candidate:
            break
        candidate = decoded
    return candidate


def _extract_google_redirect_query_url(url: str) -> str:
    """Extract origin URL from common Google redirect query params."""
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    for key in _GOOGLE_NEWS_REDIRECT_QUERY_KEYS:
        raw_val = query.get(key, [""])[0]
        candidate = _decode_url_candidate(raw_val)
        if candidate and is_safe_url(candidate):
            parsed_candidate = urlparse(candidate)
            if parsed_candidate.scheme in ("http", "https"):
                return candidate
    return ""


def _resolve_google_news_url(url: str) -> str:
    """Resolve Google News redirect URL to source URL with safe fallbacks."""
    if not url or not is_safe_url(url) or is_private_url(url):
        return ""

    parsed = urlparse(url)
    if parsed.netloc not in _GOOGLE_NEWS_HOSTS:
        return ""

    query_url = _extract_google_redirect_query_url(url)
    if query_url:
        return query_url

    resolve_timeout = min(REQUEST_TIMEOUT, 5)
    candidate = url
    for _ in range(2):
        try:
            if is_private_url(candidate):
                return ""
            resp = requests.get(
                candidate,
                timeout=resolve_timeout,
                verify=VERIFY_SSL,
                headers={"User-Agent": USER_AGENT},
                allow_redirects=False,
                stream=True,
            )
            location = resp.headers.get("Location", "").strip()
            resp.close()
            if not location:
                return ""
            decoded = _decode_url_candidate(location)
            if not decoded or not is_safe_url(decoded):
                return ""
            parsed_decoded = urlparse(decoded)
            if (
                parsed_decoded.scheme in ("http", "https")
                and parsed_decoded.netloc not in _GOOGLE_NEWS_HOSTS
                and not is_private_url(decoded)
            ):
                return decoded
            if parsed_decoded.netloc in _GOOGLE_NEWS_HOSTS:
                nested = _extract_google_redirect_query_url(decoded)
                if nested:
                    return nested
                candidate = decoded
                continue
            return ""
        except requests.exceptions.RequestException:
            return ""
    return ""


VERIFY_SSL = get_verify_ssl()

# Feed health tracking: {url: {"ok": int, "fail": int, "last_error": str}}
_feed_health: Dict[str, Dict[str, Any]] = {}


def get_feed_health() -> Dict[str, Dict[str, Any]]:
    """Return a copy of the feed health stats."""
    return dict(_feed_health)


_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_FEED_HEALTH_PATH = os.path.join(_REPO_ROOT, "_state", "feed_health.json")


def record_feed_status(
    url: str,
    status: str,
    http_code: Optional[int] = None,
    error: Optional[str] = None,
    path: str = DEFAULT_FEED_HEALTH_PATH,
) -> Dict[str, Any]:
    """Opt-in: persist one feed's status ("ok"/"error") to a JSON file.

    The file maps url -> {status, http_code, error, last_checked}. Never raises
    on I/O problems; returns the stored entry.
    """
    entry: Dict[str, Any] = {
        "status": status,
        "http_code": http_code,
        "error": error or "",
        "last_checked": datetime.now(UTC).isoformat(),
    }
    try:
        data: Dict[str, Any] = {}
        try:
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            pass  # missing or corrupt file: start fresh
        data[url] = entry
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp_path, path)
    except (OSError, ValueError) as e:
        logger.warning("Could not write feed health to %s: %s", path, e)
    return entry


def dump_feed_health(path: str = DEFAULT_FEED_HEALTH_PATH) -> None:
    """Opt-in: persist the in-memory per-run feed health as per-feed statuses."""
    for url, stats in get_feed_health().items():
        failed = stats.get("fail", 0) > 0 and stats.get("ok", 0) == 0
        record_feed_status(url, "error" if failed else "ok", error=stats.get("last_error") or None, path=path)


def _clean_rss_title(title: str) -> str:
    """Remove trailing source names and decorative markers from RSS titles."""
    cleaned = _SOURCE_SUFFIX_RE.sub("", title).strip()
    # Remove decorative prefixes like "▒종합 경제정보 미디어 - 이데일리IR▒"
    cleaned = re.sub(r"^[▒▶▷►◆◇■□●○※☆★\[\]【】〔〕]+\s*", "", cleaned)
    cleaned = re.sub(r"\s*[▒▶▷►◆◇■□●○※☆★\[\]【】〔〕]+\s*$", "", cleaned)
    # Remove Korean news category tags like "[속보]", "[단독]", "(종합)", "(1보)"
    cleaned = re.sub(r"^\s*[\[〈<]\s*(?:속보|단독|긴급|종합|1보|2보|3보|포토|영상|인터뷰)\s*[\]〉>]\s*", "", cleaned)
    cleaned = re.sub(r"^\s*\(\s*(?:속보|단독|종합|1보|2보|3보)\s*\)\s*", "", cleaned)
    return cleaned if len(cleaned) >= 10 else title


def fetch_rss_feed(
    url: str,
    source_name: str,
    tags: List[str],
    limit: int = 15,
    max_age_hours: int = 48,
    fallback_urls: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Fetch news items from an RSS feed.

    Parses <item> elements and returns a list of dicts with keys:
    title, description, link, published, source, tags.
    """
    candidates: List[str] = [url]
    if fallback_urls:
        for fallback_url in fallback_urls:
            if fallback_url and fallback_url not in candidates:
                candidates.append(fallback_url)

    parsed = urlparse(url)
    if parsed.netloc == "worldmonitor.app" and parsed.path == "/api/rss-proxy":
        original = parse_qs(parsed.query).get("url", [""])[0]
        if original:
            decoded = unquote(original)
            if decoded and decoded not in candidates:
                # Lazy import to avoid circular imports
                from .enrichment import is_private_url as _is_private_url

                if _is_private_url(decoded):
                    logger.warning("RSS SSRF blocked worldmonitor proxy URL: %s", decoded[:80])
                else:
                    candidates.append(decoded)

    last_error: Optional[str] = None

    for idx, candidate_url in enumerate(candidates, start=1):
        try:
            if is_private_url(candidate_url):
                raise requests.exceptions.RequestException("private URL blocked")
            resp = requests.get(
                candidate_url,
                timeout=REQUEST_TIMEOUT,
                verify=VERIFY_SSL,
                headers={"User-Agent": USER_AGENT},
            )
            resp.raise_for_status()
            # Force UTF-8 for feeds that don't declare charset properly
            # (e.g. Google News Korean RSS returns UTF-8 but headers may say ISO-8859-1)
            force_utf8_if_mislabelled(resp)
            soup = BeautifulSoup(resp.text, "xml")

            items = []
            entries = soup.find_all("item")[:limit]
            is_atom = False
            if not entries:
                entries = soup.find_all("entry")[:limit]
                is_atom = True

            for entry in entries:
                title_el = entry.find("title")

                if is_atom:
                    link_el = entry.find("link")
                    link_val = link_el.get("href", "") if link_el else ""
                    date_el = entry.find("updated") or entry.find("published")
                    desc_el = entry.find("summary") or entry.find("content")
                else:
                    link_el = entry.find("link")
                    link_val = link_el.get_text(strip=True) if link_el else ""
                    date_el = entry.find("pubDate")
                    desc_el = entry.find("description")

                title = sanitize_string(title_el.get_text(strip=True), 300) if title_el else ""
                if not title:
                    continue

                description = ""
                if desc_el:
                    raw_desc = desc_el.get_text(strip=True)
                    cleaned_desc = BeautifulSoup(raw_desc, "html.parser").get_text(" ", strip=True)
                    # Remove Korean news boilerplate
                    cleaned_desc = re.sub(
                        r"(?:무단\s*전재\s*및\s*재배포\s*금지|저작권자\s*©[^.]*\.|"
                        r"기사제보[^.]*\.|ⓒ[^.]*\.)",
                        "",
                        cleaned_desc,
                    )
                    # Remove trailing whitespace/dots artifacts
                    cleaned_desc = re.sub(r"\s*\.{2,}\s*$", "", cleaned_desc)
                    cleaned_desc = re.sub(r"\s+", " ", cleaned_desc).strip()
                    # Drop/recover mojibake before length truncation so downstream
                    # enrichment can fall back to synthetic descriptions.
                    cleaned_desc = _sanitize_mojibake(cleaned_desc)
                    description = truncate_sentence(sanitize_string(cleaned_desc, 1500), 1000)

                published_str = date_el.get_text(strip=True) if date_el else ""

                if max_age_hours and published_str:
                    pub_dt = parse_date(published_str)
                    if pub_dt:
                        cutoff = datetime.now(UTC) - timedelta(hours=max_age_hours)
                        if pub_dt < cutoff:
                            continue

                title = remove_sponsored_text(title)
                title = _clean_rss_title(title)
                description = remove_sponsored_text(description)

                # Validate link URL scheme to prevent XSS via javascript:/data: URLs
                if link_val and not is_safe_url(link_val):
                    logger.warning("RSS %s: blocked unsafe URL scheme: %s", source_name, link_val[:80])
                    link_val = ""

                # Extract image URL from RSS entry
                image_url = ""
                # 1. media:content (most common for news RSS)
                # BS4 xml parser may strip namespace prefix → try both
                media = entry.find("media:content") or entry.find("content", attrs={"url": True})
                if media and media.get("url"):
                    _u = media["url"]
                    if str(_u).startswith(("http://", "https://")):
                        image_url = _u
                    else:
                        logger.debug("RSS image blocked unsafe scheme (media:content): %s", str(_u)[:80])
                # 2. media:thumbnail
                if not image_url:
                    thumb = entry.find("media:thumbnail") or entry.find("thumbnail", attrs={"url": True})
                    if thumb and thumb.get("url"):
                        _u = thumb["url"]
                        if str(_u).startswith(("http://", "https://")):
                            image_url = _u
                        else:
                            logger.debug("RSS image blocked unsafe scheme (media:thumbnail): %s", str(_u)[:80])
                # 3. enclosure (podcast/media feeds)
                if not image_url:
                    enclosure = entry.find("enclosure")
                    if enclosure and enclosure.get("url"):
                        enc_type = str(enclosure.get("type", "") or "")
                        if enc_type.startswith("image/") or enc_type == "":
                            _u = enclosure["url"]
                            if str(_u).startswith(("http://", "https://")):
                                image_url = _u
                            else:
                                logger.debug("RSS image blocked unsafe scheme (enclosure): %s", str(_u)[:80])
                # 4. Embedded <img> in description HTML
                if not image_url and desc_el:
                    raw_html = str(desc_el)
                    img_match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', raw_html)
                    if img_match:
                        _u = img_match.group(1)
                        if _u.startswith(("http://", "https://")):
                            image_url = _u
                        else:
                            logger.debug("RSS image blocked unsafe scheme (img src): %s", _u[:80])

                # `<source url="">` in Google News RSS is the **publisher's site**,
                # not the article (see `_is_article_url`). Only accept it when it
                # actually points at an item.
                original_url = ""
                source_el = entry.find("source")
                if source_el and source_el.get("url"):
                    candidate_orig = str(source_el["url"]).strip()
                    if candidate_orig and is_safe_url(candidate_orig) and _is_article_url(candidate_orig):
                        original_url = candidate_orig

                if link_val and urlparse(str(link_val)).netloc in _GOOGLE_NEWS_HOSTS:
                    resolved_google_url = _resolve_google_news_url(link_val)
                    if resolved_google_url:
                        original_url = original_url or resolved_google_url
                        link_val = resolved_google_url

                item_data = {
                    "title": title,
                    "description": description,
                    "link": link_val,
                    "published": published_str,
                    "source": source_name,
                    "tags": tags,
                }
                if original_url:
                    item_data["original_url"] = original_url
                if image_url and not is_http_image_url(image_url):
                    logger.warning("RSS %s: blocked non-http image URL: %s", source_name, image_url[:80])
                    image_url = ""

                if image_url:
                    item_data["image"] = image_url

                items.append(item_data)

            logger.info(
                "RSS %s: fetched %d items%s",
                source_name,
                len(items),
                "" if idx == 1 else f" (fallback {idx - 1})",
            )
            _feed_health.setdefault(url, {"ok": 0, "fail": 0, "last_error": ""})
            _feed_health[url]["ok"] += 1
            _feed_health[url]["last_error"] = ""
            return items
        except requests.exceptions.RequestException as e:
            last_error = str(e)
            logger.warning(
                "RSS %s fetch failed (%d/%d): %s",
                source_name,
                idx,
                len(candidates),
                e,
            )

    _feed_health.setdefault(url, {"ok": 0, "fail": 0, "last_error": ""})
    _feed_health[url]["fail"] += 1
    _feed_health[url]["last_error"] = last_error or "unknown"
    return []


def fetch_rss_feeds_concurrent(
    feeds: list,
    max_workers: int = 5,
) -> list:
    """Fetch multiple RSS feeds concurrently.

    Parameters
    ----------
    feeds : list of tuples
        Each tuple is ``(url, source_name, tags)`` and optionally
        ``(url, source_name, tags, limit, max_age_hours)``.
    max_workers : int
        Maximum number of parallel threads (default 5).

    Returns
    -------
    list
        Combined list of news items from all feeds.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    all_items: List[Dict[str, Any]] = []

    def _fetch_one(feed_tuple):
        url, name, tags = feed_tuple[0], feed_tuple[1], feed_tuple[2]
        limit = feed_tuple[3] if len(feed_tuple) > 3 else 15
        max_age = feed_tuple[4] if len(feed_tuple) > 4 else 48
        options = feed_tuple[5] if len(feed_tuple) > 5 and isinstance(feed_tuple[5], dict) else {}
        fallback_urls = options.get("fallback_urls", [])
        return fetch_rss_feed(
            url,
            name,
            tags,
            limit=limit,
            max_age_hours=max_age,
            fallback_urls=fallback_urls,
        )

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_fetch_one, f): f for f in feeds}
        for future in as_completed(futures):
            try:
                items = future.result(timeout=25)
                all_items.extend(items)
            except TimeoutError:
                feed = futures[future]
                logger.warning("RSS fetch timed out for %s", feed[1])
            except Exception as e:
                feed = futures[future]
                logger.warning("Concurrent RSS fetch failed for %s: %s", feed[1], e)

    return all_items
