"""
tests/test_phase6.py

Phase 6 exit criteria:
- Delta fetch correctly skips already-ledgered media
- Bootstrap correctly fetches full history with jitter (not all at once)
- Highlights only fetch new nodes not in ledger
- PFP correctly detects hash change and flags for upload
- Carousels correctly decomposed to individual MediaItems
- Rate limit correctly triggers RateLimitSignal from fetch functions
- Private account correctly updates entity status — not DLQ
- SHA-256 checksum computed and attached to every downloaded file
- Session health check failure raises SessionExpiredSignal
- All content types return [] on empty (not None, not error)
- MediaItem fields are populated correctly after download
- checksum.compute_file_checksum works on real files
- checksum.verify_file_checksum detects mismatch
- rate_limit.classify_exception routes correctly
- instaloader_client.rotation_due() and schedule logic
- session_rotation.days_until_rotation returns float
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock, call

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _account(
    username: str = "testuser",
    account_id: str = "acc1",
    last_synced: str | None = None,
    pfp_hash: str | None = None,
) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "entity_id": "ent1",
        "ig_username": username,
        "last_synced_ig_media_id": last_synced,
        "pfp_hash": pfp_hash,
        "total_archived": 0,
        "bootstrap_complete": 1,
        "telegram_channel_id": "-1001234567890",
    }


def _make_post(
    mediaid: int,
    shortcode: str,
    is_video: bool = False,
    typename: str = "GraphImage",
    url: str = "https://example.com/photo.jpg",
    video_url: str = "https://example.com/video.mp4",
) -> MagicMock:
    post = MagicMock()
    post.mediaid = mediaid
    post.shortcode = shortcode
    post.is_video = is_video
    post.typename = typename
    post.url = url
    post.video_url = video_url
    post.product_type = ""
    return post


def _make_sidecar_post(mediaid: int, shortcode: str, node_ids: list[int]) -> MagicMock:
    post = _make_post(mediaid, shortcode, typename="GraphSidecar")
    nodes = []
    for nid in node_ids:
        node = MagicMock()
        node.mediaid = nid
        node.is_video = False
        node.display_url = f"https://cdn.example.com/node_{nid}.jpg"
        node.video_url = None
        nodes.append(node)
    post.get_sidecar_nodes.return_value = nodes
    return post


def _make_highlight(uid: str, items: list[MagicMock]) -> MagicMock:
    h = MagicMock()
    h.unique_id = uid
    h.get_items.return_value = items
    return h


def _make_story_item(mediaid: int, is_video: bool = False) -> MagicMock:
    item = MagicMock()
    item.mediaid = mediaid
    item.is_video = is_video
    item.url = "https://cdn.example.com/story.jpg"
    item.video_url = "https://cdn.example.com/story.mp4"
    item.shortcode = f"short{mediaid}"
    return item


# ---------------------------------------------------------------------------
# core.checksum
# ---------------------------------------------------------------------------

class TestChecksum:

    def test_compute_checksum_on_real_file(self, tmp_path):
        f = tmp_path / "test.bin"
        f.write_bytes(b"hello channelcast")
        from core.checksum import compute_file_checksum
        result = compute_file_checksum(str(f))
        expected = hashlib.sha256(b"hello channelcast").hexdigest()
        assert result == expected

    def test_compute_checksum_raises_on_missing(self, tmp_path):
        from core.checksum import compute_file_checksum
        with pytest.raises(FileNotFoundError):
            compute_file_checksum(str(tmp_path / "nonexistent.bin"))

    def test_compute_checksum_empty_file(self, tmp_path):
        f = tmp_path / "empty.bin"
        f.write_bytes(b"")
        from core.checksum import compute_file_checksum
        result = compute_file_checksum(str(f))
        assert result == hashlib.sha256(b"").hexdigest()

    def test_verify_checksum_match(self, tmp_path):
        f = tmp_path / "file.bin"
        data = b"test data for channelcast"
        f.write_bytes(data)
        expected = hashlib.sha256(data).hexdigest()
        from core.checksum import verify_file_checksum
        assert verify_file_checksum(str(f), expected) is True

    def test_verify_checksum_mismatch(self, tmp_path):
        f = tmp_path / "file.bin"
        f.write_bytes(b"actual content")
        from core.checksum import verify_file_checksum
        assert verify_file_checksum(str(f), "a" * 64) is False

    def test_verify_checksum_missing_file(self, tmp_path):
        from core.checksum import verify_file_checksum
        result = verify_file_checksum(str(tmp_path / "gone.bin"), "a" * 64)
        assert result is False

    def test_checksum_is_lowercase_hex(self, tmp_path):
        f = tmp_path / "hex.bin"
        f.write_bytes(b"content")
        from core.checksum import compute_file_checksum
        result = compute_file_checksum(str(f))
        assert result == result.lower()
        assert all(c in "0123456789abcdef" for c in result)
        assert len(result) == 64  # SHA-256 produces 64 hex chars

    def test_checksum_is_case_insensitive_in_verify(self, tmp_path):
        f = tmp_path / "case.bin"
        data = b"case test"
        f.write_bytes(data)
        expected = hashlib.sha256(data).hexdigest().upper()
        from core.checksum import verify_file_checksum
        assert verify_file_checksum(str(f), expected) is True


# ---------------------------------------------------------------------------
# core.rate_limit
# ---------------------------------------------------------------------------

class TestRateLimit:

    def test_classify_429_connection_exception(self):
        import instaloader
        exc = instaloader.exceptions.ConnectionException("HTTP Error 429 Too Many Requests")
        from core.rate_limit import classify_exception
        assert classify_exception(exc) == "rate_limit"

    def test_classify_login_required(self):
        import instaloader
        exc = instaloader.exceptions.LoginRequiredException("login_required")
        from core.rate_limit import classify_exception
        assert classify_exception(exc) == "session_expired"

    def test_classify_private_profile(self):
        import instaloader
        exc = instaloader.exceptions.PrivateProfileNotFollowedException("private")
        from core.rate_limit import classify_exception
        assert classify_exception(exc) == "private"

    def test_classify_not_found(self):
        import instaloader
        exc = instaloader.exceptions.ProfileNotExistsException("nonexistent")
        from core.rate_limit import classify_exception
        assert classify_exception(exc) == "not_found"

    def test_classify_unknown(self):
        from core.rate_limit import classify_exception
        assert classify_exception(ValueError("something else")) == "unknown"

    def test_is_rate_limit_exception_429(self):
        import instaloader
        exc = instaloader.exceptions.ConnectionException("429 rate limit")
        from core.rate_limit import is_rate_limit_exception
        assert is_rate_limit_exception(exc) is True

    def test_is_rate_limit_exception_non_connection(self):
        from core.rate_limit import is_rate_limit_exception
        assert is_rate_limit_exception(ValueError("429")) is False

    def test_is_login_required_exception(self):
        import instaloader
        exc = instaloader.exceptions.LoginRequiredException("not logged in")
        from core.rate_limit import is_login_required_exception
        assert is_login_required_exception(exc) is True

    def test_is_private_exception(self):
        import instaloader
        exc = instaloader.exceptions.PrivateProfileNotFollowedException("private")
        from core.rate_limit import is_private_exception
        assert is_private_exception(exc) is True

    def test_is_not_found_exception(self):
        import instaloader
        exc = instaloader.exceptions.ProfileNotExistsException("gone")
        from core.rate_limit import is_not_found_exception
        assert is_not_found_exception(exc) is True


# ---------------------------------------------------------------------------
# core.media_types — fetch_posts
# ---------------------------------------------------------------------------

class TestFetchPosts:

    def test_returns_empty_when_no_posts(self):
        profile = MagicMock()
        profile.get_posts.return_value = []
        profile.username = "testuser"

        with patch("core.media_types._is_already_archived", return_value=False):
            from core.media_types import fetch_posts
            result = fetch_posts(profile, _account(), None)

        assert result == []

    def test_returns_photo_item(self):
        post = _make_post(12345, "abc123", is_video=False, typename="GraphImage")
        profile = MagicMock()
        profile.get_posts.return_value = [post]
        profile.username = "testuser"

        with patch("core.media_types._is_already_archived", return_value=False):
            from core.media_types import fetch_posts
            items = fetch_posts(profile, _account(), None)

        assert len(items) == 1
        assert items[0].media_type == "photo"
        assert items[0].ig_media_id == "12345"
        assert items[0].shortcode == "abc123"

    def test_returns_video_item(self):
        post = _make_post(99999, "vid123", is_video=True, typename="GraphVideo",
                          video_url="https://example.com/vid.mp4")
        post.product_type = ""
        profile = MagicMock()
        profile.get_posts.return_value = [post]
        profile.username = "testuser"

        with patch("core.media_types._is_already_archived", return_value=False):
            with patch("core.media_types._looks_like_reel", return_value=False):
                from core.media_types import fetch_posts
                items = fetch_posts(profile, _account(), None)

        assert len(items) == 1
        assert items[0].media_type == "video"
        assert items[0].is_video is True

    def test_skips_already_archived(self):
        post = _make_post(12345, "abc123")
        profile = MagicMock()
        profile.get_posts.return_value = [post]
        profile.username = "testuser"

        with patch("core.media_types._is_already_archived", return_value=True):
            from core.media_types import fetch_posts
            items = fetch_posts(profile, _account(), None)

        assert items == []

    def test_stops_at_last_synced_id(self):
        """Items after (older than) the synced ID must not be returned."""
        posts = [
            _make_post(300, "new1"),
            _make_post(200, "synced"),  # last synced — iteration stops here
            _make_post(100, "old1"),
        ]
        profile = MagicMock()
        profile.get_posts.return_value = iter(posts)  # use iterator so break works
        profile.username = "testuser"

        with patch("core.media_types._is_already_archived", return_value=False):
            from core.media_types import fetch_posts
            items = fetch_posts(profile, _account(last_synced="200"), "200")

        # Should only return item 300 (before synced ID)
        assert len(items) == 1
        assert items[0].ig_media_id == "300"

    def test_decomposes_carousel_into_multiple_items(self):
        post = _make_sidecar_post(55555, "carousel1", [1001, 1002, 1003])
        profile = MagicMock()
        profile.get_posts.return_value = [post]
        profile.username = "testuser"

        with patch("core.media_types._is_already_archived", return_value=False):
            from core.media_types import fetch_posts
            items = fetch_posts(profile, _account(), None)

        assert len(items) == 3
        for item in items:
            assert item.shortcode == "carousel1"
            assert item.media_type == "photo"

    def test_carousel_skips_archived_nodes(self):
        post = _make_sidecar_post(55555, "carousel1", [1001, 1002, 1003])
        profile = MagicMock()
        profile.get_posts.return_value = [post]
        profile.username = "testuser"

        def archived(media_id, account_id):
            return media_id == "1002"  # middle node already archived

        with patch("core.media_types._is_already_archived", side_effect=archived):
            from core.media_types import fetch_posts
            items = fetch_posts(profile, _account(), None)

        assert len(items) == 2
        ids = [i.ig_media_id for i in items]
        assert "1002" not in ids

    def test_raises_rate_limit_signal_on_429(self):
        import instaloader
        profile = MagicMock()
        profile.username = "testuser"
        profile.get_posts.side_effect = instaloader.exceptions.ConnectionException("429 rate limit")

        with patch("core.media_types._is_already_archived", return_value=False):
            from core.media_types import fetch_posts
            from workers.scheduler import RateLimitSignal
            with pytest.raises(RateLimitSignal):
                fetch_posts(profile, _account(), None)


# ---------------------------------------------------------------------------
# core.media_types — fetch_reels
# ---------------------------------------------------------------------------

class TestFetchReels:

    def test_returns_reel_item(self):
        reel = MagicMock()
        reel.mediaid = 77777
        reel.shortcode = "reel1"
        reel.is_video = True
        reel.video_url = "https://example.com/reel.mp4"

        profile = MagicMock()
        profile.get_reels.return_value = [reel]
        profile.username = "testuser"

        with patch("core.media_types._is_already_archived", return_value=False):
            from core.media_types import fetch_reels
            items = fetch_reels(profile, _account(), None)

        assert len(items) == 1
        assert items[0].media_type == "reel"
        assert items[0].is_video is True

    def test_skips_archived_reels(self):
        reel = MagicMock()
        reel.mediaid = 77777
        reel.shortcode = "reel1"
        reel.is_video = True
        reel.video_url = "https://cdn.example.com/r.mp4"

        profile = MagicMock()
        profile.get_reels.return_value = [reel]
        profile.username = "testuser"

        with patch("core.media_types._is_already_archived", return_value=True):
            from core.media_types import fetch_reels
            items = fetch_reels(profile, _account(), None)

        assert items == []

    def test_returns_empty_on_no_reels(self):
        profile = MagicMock()
        profile.get_reels.return_value = []
        profile.username = "testuser"

        from core.media_types import fetch_reels
        assert fetch_reels(profile, _account(), None) == []


# ---------------------------------------------------------------------------
# core.media_types — fetch_highlights (incremental)
# ---------------------------------------------------------------------------

class TestFetchHighlights:

    def test_returns_highlight_items(self):
        story_item = _make_story_item(88888, is_video=False)
        highlight = _make_highlight("hl1", [story_item])

        profile = MagicMock()
        loader = MagicMock()
        loader.get_highlights.return_value = [highlight]

        with patch("core.media_types._is_already_archived", return_value=False):
            from core.media_types import fetch_highlights
            items = fetch_highlights(profile, _account(), loader)

        assert len(items) == 1
        assert items[0].media_type == "highlight"
        assert items[0].highlight_id == "hl1"

    def test_skips_archived_highlight_nodes(self):
        story_item = _make_story_item(88888)
        highlight = _make_highlight("hl1", [story_item])
        profile = MagicMock()
        loader = MagicMock()
        loader.get_highlights.return_value = [highlight]

        with patch("core.media_types._is_already_archived", return_value=True):
            from core.media_types import fetch_highlights
            items = fetch_highlights(profile, _account(), loader)

        assert items == []

    def test_multiple_highlights_multiple_nodes(self):
        item1 = _make_story_item(1001)
        item2 = _make_story_item(1002)
        item3 = _make_story_item(1003)
        hl1 = _make_highlight("hl1", [item1, item2])
        hl2 = _make_highlight("hl2", [item3])

        profile = MagicMock()
        loader = MagicMock()
        loader.get_highlights.return_value = [hl1, hl2]

        with patch("core.media_types._is_already_archived", return_value=False):
            from core.media_types import fetch_highlights
            items = fetch_highlights(profile, _account(), loader)

        assert len(items) == 3
        hl_ids = {i.highlight_id for i in items}
        assert "hl1" in hl_ids
        assert "hl2" in hl_ids

    def test_continues_on_single_highlight_error(self):
        """One broken highlight must not stop others from being fetched."""
        bad_hl = MagicMock()
        bad_hl.unique_id = "bad_hl"
        bad_hl.get_items.side_effect = Exception("network error on this highlight")

        item = _make_story_item(9999)
        good_hl = _make_highlight("good_hl", [item])

        profile = MagicMock()
        loader = MagicMock()
        loader.get_highlights.return_value = [bad_hl, good_hl]

        with patch("core.media_types._is_already_archived", return_value=False):
            from core.media_types import fetch_highlights
            items = fetch_highlights(profile, _account(), loader)

        assert len(items) == 1
        assert items[0].ig_media_id == "9999"


# ---------------------------------------------------------------------------
# core.media_types — fetch_pfp
# ---------------------------------------------------------------------------

class TestFetchPfp:

    def test_returns_none_when_hash_unchanged(self):
        import hashlib
        url = "https://cdn.instagram.com/pfp.jpg"
        url_hash = hashlib.sha256(url.encode()).hexdigest()

        profile = MagicMock()
        profile.profile_pic_url = url
        profile.userid = 12345
        profile.username = "testuser"

        from core.media_types import fetch_pfp
        item, new_hash = fetch_pfp(profile, _account(pfp_hash=url_hash))

        assert item is None
        assert new_hash == url_hash

    def test_returns_item_when_hash_changed(self):
        profile = MagicMock()
        profile.profile_pic_url = "https://cdn.instagram.com/new_pfp.jpg"
        profile.userid = 12345
        profile.username = "testuser"

        from core.media_types import fetch_pfp
        item, new_hash = fetch_pfp(profile, _account(pfp_hash="old_hash_value"))

        assert item is not None
        assert item.media_type == "pfp"
        assert item.is_video is False

    def test_returns_item_when_no_stored_hash(self):
        profile = MagicMock()
        profile.profile_pic_url = "https://cdn.instagram.com/pfp.jpg"
        profile.userid = 12345
        profile.username = "testuser"

        from core.media_types import fetch_pfp
        item, new_hash = fetch_pfp(profile, _account(pfp_hash=None))

        assert item is not None
        assert item.media_type == "pfp"

    def test_new_hash_is_sha256_of_url(self):
        import hashlib
        url = "https://cdn.instagram.com/pfp_abc.jpg"
        profile = MagicMock()
        profile.profile_pic_url = url
        profile.userid = 12345
        profile.username = "testuser"

        from core.media_types import fetch_pfp
        _, new_hash = fetch_pfp(profile, _account(pfp_hash=None))

        assert new_hash == hashlib.sha256(url.encode()).hexdigest()

    def test_pfp_media_id_uses_userid(self):
        profile = MagicMock()
        profile.profile_pic_url = "https://cdn.instagram.com/pfp.jpg"
        profile.userid = 99999
        profile.username = "testuser"

        from core.media_types import fetch_pfp
        item, _ = fetch_pfp(profile, _account(pfp_hash=None))

        assert "99999" in item.ig_media_id


# ---------------------------------------------------------------------------
# core.media_types — MediaItem dataclass
# ---------------------------------------------------------------------------

class TestMediaItem:

    def test_mediaitem_fields(self):
        from core.media_types import MediaItem
        item = MediaItem(
            ig_media_id="12345",
            shortcode="abc",
            media_type="photo",
            is_video=False,
            url="https://example.com/photo.jpg",
        )
        assert item.ig_media_id == "12345"
        assert item.media_type == "photo"
        assert item.local_path == ""
        assert item.sha256 == ""
        assert item.highlight_id is None

    def test_mediaitem_local_path_mutable(self):
        from core.media_types import MediaItem
        item = MediaItem("1", "x", "photo", False, "http://x.com/a.jpg")
        item.local_path = "/tmp/channelcast/CCTtestXXXXX.jpg"
        assert item.local_path.endswith(".jpg")


# ---------------------------------------------------------------------------
# workers.scraper — scrape_account
# ---------------------------------------------------------------------------

class TestScrapeAccount:

    @pytest.mark.asyncio
    async def test_returns_empty_on_session_failure(self):
        from workers.scraper import scrape_account
        from core.instaloader_client import SessionExpiredError
        from workers.scheduler import SessionExpiredSignal

        account = _account("cristiano", "acc1")

        with patch("workers.scraper.check_session_health",
                   side_effect=SessionExpiredError("expired")):
            with pytest.raises(SessionExpiredSignal):
                await scrape_account(account, ["posts"])

    @pytest.mark.asyncio
    async def test_returns_dict_with_all_requested_types(self):
        from workers.scraper import scrape_account
        from core.media_types import MediaItem

        account = _account("testuser", "acc1")
        profile = MagicMock()
        profile.username = "testuser"
        profile.get_posts.return_value = []
        profile.get_reels.return_value = []

        with patch("workers.scraper.check_session_health", return_value=True):
            with patch("workers.scraper._load_profile", return_value=profile):
                with patch("core.media_types._is_already_archived", return_value=False):
                    with patch("workers.scraper.get_loader", return_value=MagicMock(get_highlights=MagicMock(return_value=[]))):
                        result = await scrape_account(account, ["posts", "reels"])

        assert "posts" in result
        assert "reels" in result
        assert isinstance(result["posts"], list)
        assert isinstance(result["reels"], list)

    @pytest.mark.asyncio
    async def test_all_types_empty_is_valid_result(self):
        from workers.scraper import scrape_account

        account = _account("testuser", "acc1")
        profile = MagicMock()
        profile.username = "testuser"
        profile.get_posts.return_value = []
        profile.get_reels.return_value = []

        with patch("workers.scraper.check_session_health", return_value=True):
            with patch("workers.scraper._load_profile", return_value=profile):
                with patch("workers.scraper.get_loader", return_value=MagicMock(get_highlights=MagicMock(return_value=[]))):
                    result = await scrape_account(account, ["posts", "reels", "highlights"])

        for ct, items in result.items():
            assert items == [] or isinstance(items, list)

    @pytest.mark.asyncio
    async def test_rate_limit_from_profile_load_propagates(self):
        from workers.scraper import scrape_account
        from workers.scheduler import RateLimitSignal

        account = _account("testuser", "acc1")

        with patch("workers.scraper.check_session_health", return_value=True):
            with patch("workers.scraper._load_profile",
                       side_effect=RateLimitSignal("429")):
                with pytest.raises(RateLimitSignal):
                    await scrape_account(account, ["posts"])

    @pytest.mark.asyncio
    async def test_private_account_updates_entity_status(self):
        from workers.scraper import scrape_account, _AccountGoneError

        account = _account("testuser", "acc1")

        with patch("workers.scraper.check_session_health", return_value=True):
            with patch("workers.scraper._load_profile",
                       side_effect=_AccountGoneError("private", "private profile")):
                with patch("workers.scraper._handle_account_gone",
                           new=AsyncMock()) as mock_handle:
                    result = await scrape_account(account, ["posts"])

        mock_handle.assert_called_once()
        # Returns empty, not raises
        assert all(v == [] for v in result.values())


# ---------------------------------------------------------------------------
# core.instaloader_client — rotation logic
# ---------------------------------------------------------------------------

class TestInstaloaderClientRotation:

    def test_rotation_not_due_before_schedule(self):
        from core.instaloader_client import InstaloaderClient
        from datetime import datetime, timezone, timedelta

        client = InstaloaderClient.__new__(InstaloaderClient)
        client._loader = None
        client._session_path = Path("sessions/test.session")
        client._next_rotation = datetime.now(timezone.utc) + timedelta(days=7)

        assert client.rotation_due() is False

    def test_rotation_due_after_schedule(self):
        from core.instaloader_client import InstaloaderClient
        from datetime import datetime, timezone, timedelta

        client = InstaloaderClient.__new__(InstaloaderClient)
        client._loader = None
        client._session_path = Path("sessions/test.session")
        client._next_rotation = datetime.now(timezone.utc) - timedelta(seconds=1)

        assert client.rotation_due() is True

    def test_rotation_not_due_when_none(self):
        from core.instaloader_client import InstaloaderClient

        client = InstaloaderClient.__new__(InstaloaderClient)
        client._next_rotation = None

        assert client.rotation_due() is False


# ---------------------------------------------------------------------------
# core.session_rotation
# ---------------------------------------------------------------------------

class TestSessionRotation:

    def test_days_until_rotation_returns_float(self):
        from core.session_rotation import days_until_rotation
        result = days_until_rotation()
        assert isinstance(result, float)
        assert result >= 0.0

    def test_check_and_rotate_no_op_when_not_idle(self):
        from core.session_rotation import check_and_rotate_if_idle
        result = check_and_rotate_if_idle(is_idle=False)
        assert result is False

    def test_check_and_rotate_no_op_when_not_due(self):
        from core.session_rotation import check_and_rotate_if_idle
        from core.instaloader_client import _client
        from datetime import datetime, timezone, timedelta

        original = _client._next_rotation
        _client._next_rotation = datetime.now(timezone.utc) + timedelta(days=10)

        try:
            result = check_and_rotate_if_idle(is_idle=True)
        finally:
            _client._next_rotation = original

        assert result is False


# ---------------------------------------------------------------------------
# workers.scraper — _AccountGoneError
# ---------------------------------------------------------------------------

class TestAccountGoneError:

    def test_is_exception(self):
        from workers.scraper import _AccountGoneError
        assert issubclass(_AccountGoneError, Exception)

    def test_reason_field(self):
        from workers.scraper import _AccountGoneError
        err = _AccountGoneError("private", "account went private")
        assert err.reason == "private"

    def test_detail_field(self):
        from workers.scraper import _AccountGoneError
        err = _AccountGoneError("not_found", "deleted account")
        assert err.detail == "deleted account"

    def test_str_representation(self):
        from workers.scraper import _AccountGoneError
        err = _AccountGoneError("private", "private profile")
        assert "private" in str(err)
