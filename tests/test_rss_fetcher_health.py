import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from common import rss_fetcher  # noqa: E402


def test_record_feed_status_writes_entry(tmp_path):
    path = tmp_path / "state" / "feed_health.json"
    entry = rss_fetcher.record_feed_status("https://a.example/rss", "ok", http_code=200, path=str(path))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["https://a.example/rss"]["status"] == "ok"
    assert data["https://a.example/rss"]["http_code"] == 200
    assert data["https://a.example/rss"]["last_checked"] == entry["last_checked"]


def test_record_feed_status_merges_and_overwrites(tmp_path):
    path = tmp_path / "h.json"
    rss_fetcher.record_feed_status("https://a.example/rss", "ok", http_code=200, path=str(path))
    rss_fetcher.record_feed_status("https://b.example/rss", "error", http_code=403, error="Forbidden", path=str(path))
    rss_fetcher.record_feed_status("https://a.example/rss", "error", error="timeout", path=str(path))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data) == {"https://a.example/rss", "https://b.example/rss"}
    assert data["https://a.example/rss"]["status"] == "error"
    assert data["https://b.example/rss"]["error"] == "Forbidden"


def test_record_feed_status_recovers_from_corrupt_file(tmp_path):
    path = tmp_path / "h.json"
    path.write_text("{not json", encoding="utf-8")
    rss_fetcher.record_feed_status("https://a.example/rss", "ok", path=str(path))
    assert json.loads(path.read_text(encoding="utf-8"))["https://a.example/rss"]["status"] == "ok"


def test_record_feed_status_swallows_io_errors(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    entry = rss_fetcher.record_feed_status("https://a.example/rss", "ok", path=str(blocker / "sub" / "h.json"))
    assert entry["status"] == "ok"


def test_dump_feed_health_uses_in_memory_stats(tmp_path, monkeypatch):
    monkeypatch.setattr(
        rss_fetcher,
        "_feed_health",
        {
            "https://ok.example/rss": {"ok": 2, "fail": 0, "last_error": ""},
            "https://bad.example/rss": {"ok": 0, "fail": 1, "last_error": "403 Forbidden"},
        },
    )
    path = tmp_path / "h.json"
    rss_fetcher.dump_feed_health(str(path))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["https://ok.example/rss"]["status"] == "ok"
    assert data["https://bad.example/rss"]["status"] == "error"
    assert data["https://bad.example/rss"]["error"] == "403 Forbidden"
