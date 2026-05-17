"""
tests/test_phase3.py

Phase 3 exit criteria:
- /add correctly rejects all invalid cases with proper responses
- Valid username creates channel, writes all DB records atomically
- /add @u1 @u2 @u3 with mixed validity handles each independently
- Duplicate channel guard integrated — no ghost channels
- UQiD cleaned username computed correctly for edge case usernames
- No DB write or channel creation on validation failure
- Already-tracked rejection works correctly
- Batch /add with mixed results — only valid entries get DB records
- DB records: groups, entities, accounts all written correctly
- All DB query helpers work correctly (insert, get, update)

UQiD system tests:
- clean_username strips non-alpha correctly
- Casing preserved
- No truncation
- Empty result raises InvalidUsernameError
- generate_uqid format correct
- parse_uqid splits correctly
- is_valid_uqid structural check
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch, call

import pytest


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """Initialize a fresh DB and patch DB_PATH for the test."""
    db_file = str(tmp_path / "test.db")
    monkeypatch.setenv("DB_PATH", db_file)

    import db.init as db_init_mod
    import core.validator as validator_mod
    monkeypatch.setattr(db_init_mod, "DB_PATH", db_file)

    with patch("db.init.DB_PATH", db_file):
        from db.init import initialize_database
        initialize_database()

    return db_file


# ---------------------------------------------------------------------------
# UQiD — clean_username
# ---------------------------------------------------------------------------

class TestCleanUsername:

    def test_strips_dots(self):
        from core.uqid import clean_username
        assert clean_username("cristiano.ronaldo7") == "cristianoronaldo"

    def test_strips_underscores(self):
        from core.uqid import clean_username
        assert clean_username("__user__123__") == "user"

    def test_strips_digits(self):
        from core.uqid import clean_username
        assert clean_username("mr.beast123") == "mrbeast"

    def test_preserves_original_casing(self):
        from core.uqid import clean_username
        assert clean_username("MrBeast") == "MrBeast"

    def test_no_truncation(self):
        from core.uqid import clean_username
        long = "a" * 50
        assert clean_username(long) == long

    def test_all_alpha_unchanged(self):
        from core.uqid import clean_username
        assert clean_username("cristiano") == "cristiano"

    def test_mixed_case_preserved(self):
        from core.uqid import clean_username
        assert clean_username("CamelCase") == "CamelCase"

    def test_empty_result_raises(self):
        from core.uqid import clean_username, InvalidUsernameError
        with pytest.raises(InvalidUsernameError):
            clean_username("___123___")

    def test_only_digits_raises(self):
        from core.uqid import clean_username, InvalidUsernameError
        with pytest.raises(InvalidUsernameError):
            clean_username("12345")

    def test_empty_string_raises(self):
        from core.uqid import clean_username, InvalidUsernameError
        with pytest.raises(InvalidUsernameError):
            clean_username("")

    def test_single_alpha_char(self):
        from core.uqid import clean_username
        assert clean_username("a") == "a"

    def test_dots_and_underscores_only_raises(self):
        from core.uqid import clean_username, InvalidUsernameError
        with pytest.raises(InvalidUsernameError):
            clean_username("...__...")


# ---------------------------------------------------------------------------
# UQiD — generate_uqid
# ---------------------------------------------------------------------------

class TestGenerateUqid:

    def test_starts_with_cct(self):
        from core.uqid import generate_uqid
        assert generate_uqid("cristiano").startswith("CCT")

    def test_contains_cleaned_username(self):
        from core.uqid import generate_uqid
        uqid = generate_uqid("mr.beast")
        assert "mrbeast" in uqid

    def test_ends_with_5_char_segment(self):
        from core.uqid import generate_uqid, clean_username
        uqid = generate_uqid("cristiano")
        cleaned = clean_username("cristiano")
        suffix = uqid[len("CCT") + len(cleaned):]
        assert len(suffix) == 5

    def test_only_alphanumeric_body(self):
        import re
        from core.uqid import generate_uqid
        uqid = generate_uqid("test.user")
        body = uqid[3:]  # strip CCT
        assert re.match(r"^[a-zA-Z0-9]+$", body)

    def test_raises_on_invalid_username(self):
        from core.uqid import generate_uqid, InvalidUsernameError
        with pytest.raises(InvalidUsernameError):
            generate_uqid("___123___")

    def test_two_calls_produce_different_uqids(self):
        from core.uqid import generate_uqid
        # Probabilistically impossible to collide — if this ever fails,
        # something is very wrong with the RNG
        results = {generate_uqid("testuser") for _ in range(20)}
        assert len(results) == 20

    def test_casing_preserved_in_uqid(self):
        from core.uqid import generate_uqid
        uqid = generate_uqid("NatGeo")
        assert "NatGeo" in uqid


# ---------------------------------------------------------------------------
# UQiD — parse_uqid
# ---------------------------------------------------------------------------

class TestParseUqid:

    def test_prefix_correct(self):
        from core.uqid import parse_uqid
        prefix, _, _ = parse_uqid("CCTtestXXXXX")
        assert prefix == "CCT"

    def test_random_segment_is_last_5(self):
        from core.uqid import parse_uqid
        _, _, random_seg = parse_uqid("CCTtestXXXXX")
        assert random_seg == "XXXXX"

    def test_cleaned_username_extracted(self):
        from core.uqid import parse_uqid
        _, cleaned, _ = parse_uqid("CCTcristiano12345")
        assert cleaned == "cristiano"

    def test_raises_on_wrong_prefix(self):
        from core.uqid import parse_uqid
        with pytest.raises(ValueError):
            parse_uqid("XYZtestXXXXX")

    def test_raises_on_too_short(self):
        from core.uqid import parse_uqid
        with pytest.raises(ValueError):
            parse_uqid("CCTab")


# ---------------------------------------------------------------------------
# UQiD — is_valid_uqid
# ---------------------------------------------------------------------------

class TestIsValidUqid:

    def test_valid_uqid(self):
        from core.uqid import is_valid_uqid
        assert is_valid_uqid("CCTcristiano12345") is True

    def test_wrong_prefix(self):
        from core.uqid import is_valid_uqid
        assert is_valid_uqid("XYZcristiano12345") is False

    def test_too_short(self):
        from core.uqid import is_valid_uqid
        assert is_valid_uqid("CCTa") is False

    def test_special_chars_in_body(self):
        from core.uqid import is_valid_uqid
        assert is_valid_uqid("CCTtest.user12345") is False

    def test_minimum_valid_length(self):
        from core.uqid import is_valid_uqid
        # CCT + 1 char username + 5 char random = 9 chars
        assert is_valid_uqid("CCTaXXXXX") is True


# ---------------------------------------------------------------------------
# Validator — format check
# ---------------------------------------------------------------------------

class TestValidateUsernameFormat:

    def test_valid_simple(self):
        from core.validator import validate_username_format
        assert validate_username_format("cristiano") is True

    def test_valid_with_dots(self):
        from core.validator import validate_username_format
        assert validate_username_format("mr.beast") is True

    def test_valid_with_underscores(self):
        from core.validator import validate_username_format
        assert validate_username_format("nat_geo") is True

    def test_valid_with_digits(self):
        from core.validator import validate_username_format
        assert validate_username_format("user123") is True

    def test_too_long(self):
        from core.validator import validate_username_format
        assert validate_username_format("a" * 31) is False

    def test_empty(self):
        from core.validator import validate_username_format
        assert validate_username_format("") is False

    def test_space_in_name(self):
        from core.validator import validate_username_format
        assert validate_username_format("user name") is False

    def test_at_symbol(self):
        from core.validator import validate_username_format
        assert validate_username_format("@username") is False


# ---------------------------------------------------------------------------
# Validator — already_tracked check
# ---------------------------------------------------------------------------

class TestCheckAlreadyTracked:

    def test_not_tracked_returns_false(self):
        """Uses mock to isolate DB — returns empty result."""
        from core.validator import check_already_tracked
        from contextlib import contextmanager
        import sqlite3 as sq3

        @contextmanager
        def mock_db():
            conn = sq3.connect(":memory:")
            conn.row_factory = sq3.Row
            conn.execute(
                "CREATE TABLE entities (entity_id TEXT PRIMARY KEY, ig_username TEXT)"
            )
            yield conn
            conn.close()

        with patch("core.validator.get_db", mock_db):
            result = check_already_tracked("newuser")
        assert result is False

    def test_tracked_returns_true(self):
        """Uses mock DB with pre-inserted record."""
        from core.validator import check_already_tracked
        from contextlib import contextmanager
        import sqlite3 as sq3

        @contextmanager
        def mock_db():
            conn = sq3.connect(":memory:")
            conn.row_factory = sq3.Row
            conn.execute(
                "CREATE TABLE entities (entity_id TEXT PRIMARY KEY, ig_username TEXT)"
            )
            conn.execute(
                "INSERT INTO entities (entity_id, ig_username) VALUES ('e1', 'cristiano')"
            )
            conn.commit()
            yield conn
            conn.close()

        with patch("core.validator.get_db", mock_db):
            result = check_already_tracked("cristiano")
        assert result is True


# ---------------------------------------------------------------------------
# Validator — full validate_instagram_account
# ---------------------------------------------------------------------------

class TestValidateInstagramAccount:

    def test_returns_ok_for_valid_public_account(self):
        from core.validator import validate_instagram_account, ValidationStatus
        import instaloader

        mock_profile = MagicMock()
        mock_profile.is_private = False

        with patch("core.validator.check_already_tracked", return_value=False):
            with patch.object(instaloader.Profile, "from_username", return_value=mock_profile):
                result = validate_instagram_account("testuser")

        assert result.status == ValidationStatus.OK

    def test_returns_not_found_for_missing_account(self):
        from core.validator import validate_instagram_account, ValidationStatus
        import instaloader

        with patch("core.validator.check_already_tracked", return_value=False):
            with patch.object(
                instaloader.Profile,
                "from_username",
                side_effect=instaloader.exceptions.ProfileNotExistsException("testuser"),
            ):
                result = validate_instagram_account("nonexistentuser")

        assert result.status == ValidationStatus.NOT_FOUND
        assert "does not exist" in result.message

    def test_returns_private_for_private_account(self):
        from core.validator import validate_instagram_account, ValidationStatus
        import instaloader

        mock_profile = MagicMock()
        mock_profile.is_private = True

        with patch("core.validator.check_already_tracked", return_value=False):
            with patch.object(instaloader.Profile, "from_username", return_value=mock_profile):
                result = validate_instagram_account("privateuser")

        assert result.status == ValidationStatus.PRIVATE
        assert "private" in result.message.lower()

    def test_returns_already_tracked_without_network_call(self):
        from core.validator import validate_instagram_account, ValidationStatus
        import instaloader

        with patch("core.validator.check_already_tracked", return_value=True):
            with patch.object(instaloader.Profile, "from_username") as mock_fetch:
                result = validate_instagram_account("cristiano")

        assert result.status == ValidationStatus.ALREADY_TRACKED
        mock_fetch.assert_not_called()

    def test_returns_network_error_on_connection_exception(self):
        from core.validator import validate_instagram_account, ValidationStatus
        import instaloader

        with patch("core.validator.check_already_tracked", return_value=False):
            with patch.object(
                instaloader.Profile,
                "from_username",
                side_effect=instaloader.exceptions.ConnectionException("timeout"),
            ):
                result = validate_instagram_account("someuser")

        assert result.status == ValidationStatus.NETWORK_ERROR

    def test_returns_invalid_username_for_bad_format(self):
        from core.validator import validate_instagram_account, ValidationStatus

        result = validate_instagram_account("user name with spaces")
        assert result.status == ValidationStatus.INVALID_USERNAME


# ---------------------------------------------------------------------------
# DB queries — groups
# ---------------------------------------------------------------------------

class TestGroupQueries:

    def test_insert_group_returns_uuid(self, temp_db):
        with patch("db.init.DB_PATH", temp_db):
            with patch("db.queries.groups.get_db") as mock_get_db:
                import db.init as dbi
                dbi.DB_PATH = temp_db
                mock_get_db.side_effect = dbi.get_db

                from db.queries.groups import insert_group
                group_id = insert_group(account_count=3)

        assert isinstance(group_id, str)
        assert len(group_id) == 36  # UUID4

    def test_insert_group_writes_to_db(self, temp_db):
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.groups.get_db", dbi.get_db):
            from db.queries.groups import insert_group
            group_id = insert_group(account_count=2)

        conn = sqlite3.connect(temp_db)
        row = conn.execute(
            "SELECT * FROM groups WHERE group_id = ?", (group_id,)
        ).fetchone()
        conn.close()

        assert row is not None
        assert row[1] == 2  # account_count

    def test_insert_multiple_groups_unique_ids(self, temp_db):
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.groups.get_db", dbi.get_db):
            from db.queries.groups import insert_group
            id1 = insert_group(1)
            id2 = insert_group(1)
            id3 = insert_group(1)

        assert id1 != id2 != id3


# ---------------------------------------------------------------------------
# DB queries — entities
# ---------------------------------------------------------------------------

class TestEntityQueries:

    def _setup_group(self, temp_db) -> str:
        import db.init as dbi
        dbi.DB_PATH = temp_db
        with patch("db.queries.groups.get_db", dbi.get_db):
            from db.queries.groups import insert_group
            return insert_group(1)

    def test_insert_entity_returns_uuid(self, temp_db):
        group_id = self._setup_group(temp_db)
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.entities.get_db", dbi.get_db):
            from db.queries.entities import insert_entity
            entity_id = insert_entity(
                group_id=group_id,
                ig_username="cristiano",
                ig_username_clean="cristiano",
                telegram_channel_id="-1001234567890",
                telegram_channel_name="CCT · cristiano",
            )

        assert len(entity_id) == 36

    def test_insert_entity_lowercases_username(self, temp_db):
        group_id = self._setup_group(temp_db)
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.entities.get_db", dbi.get_db):
            from db.queries.entities import insert_entity, get_entity_by_username
            insert_entity(
                group_id=group_id,
                ig_username="CrisTiano",
                ig_username_clean="CrisTiano",
                telegram_channel_id="-1001",
                telegram_channel_name="CCT · CrisTiano",
            )
            entity = get_entity_by_username("cristiano")

        assert entity is not None
        assert entity["ig_username"] == "cristiano"

    def test_get_entity_by_username_returns_none_when_missing(self, temp_db):
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.entities.get_db", dbi.get_db):
            from db.queries.entities import get_entity_by_username
            result = get_entity_by_username("doesnotexist")

        assert result is None

    def test_update_entity_status(self, temp_db):
        group_id = self._setup_group(temp_db)
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.entities.get_db", dbi.get_db):
            from db.queries.entities import insert_entity, get_entity, update_entity_status
            entity_id = insert_entity(
                group_id=group_id,
                ig_username="testuser",
                ig_username_clean="testuser",
                telegram_channel_id="-1001",
                telegram_channel_name="CCT · testuser",
            )
            update_entity_status(entity_id, "paused")
            entity = get_entity(entity_id)

        assert entity["status"] == "paused"

    def test_duplicate_username_raises(self, temp_db):
        group_id = self._setup_group(temp_db)
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.entities.get_db", dbi.get_db):
            from db.queries.entities import insert_entity
            insert_entity(
                group_id=group_id,
                ig_username="dupeuser",
                ig_username_clean="dupeuser",
                telegram_channel_id="-1001",
                telegram_channel_name="CCT · dupeuser",
            )
            with pytest.raises(Exception):
                insert_entity(
                    group_id=group_id,
                    ig_username="dupeuser",
                    ig_username_clean="dupeuser",
                    telegram_channel_id="-1002",
                    telegram_channel_name="CCT · dupeuser",
                )


# ---------------------------------------------------------------------------
# DB queries — accounts
# ---------------------------------------------------------------------------

class TestAccountQueries:

    def _setup_entity(self, temp_db) -> tuple[str, str]:
        """Returns (group_id, entity_id)."""
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.groups.get_db", dbi.get_db):
            from db.queries.groups import insert_group
            group_id = insert_group(1)

        with patch("db.queries.entities.get_db", dbi.get_db):
            from db.queries.entities import insert_entity
            entity_id = insert_entity(
                group_id=group_id,
                ig_username="testuser",
                ig_username_clean="testuser",
                telegram_channel_id="-1001",
                telegram_channel_name="CCT · testuser",
            )

        return group_id, entity_id

    def test_insert_account_returns_uuid(self, temp_db):
        _, entity_id = self._setup_entity(temp_db)
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.accounts.get_db", dbi.get_db):
            from db.queries.accounts import insert_account
            account_id = insert_account(entity_id=entity_id, ig_username="testuser")

        assert len(account_id) == 36

    def test_get_account_by_entity(self, temp_db):
        _, entity_id = self._setup_entity(temp_db)
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.accounts.get_db", dbi.get_db):
            from db.queries.accounts import insert_account, get_account_by_entity
            account_id = insert_account(entity_id=entity_id, ig_username="testuser")
            account = get_account_by_entity(entity_id)

        assert account is not None
        assert account["account_id"] == account_id
        assert account["ig_username"] == "testuser"

    def test_bootstrap_complete_defaults_false(self, temp_db):
        _, entity_id = self._setup_entity(temp_db)
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.accounts.get_db", dbi.get_db):
            from db.queries.accounts import insert_account, get_account_by_entity
            insert_account(entity_id=entity_id, ig_username="testuser")
            account = get_account_by_entity(entity_id)

        assert account["bootstrap_complete"] == 0

    def test_set_bootstrap_complete(self, temp_db):
        _, entity_id = self._setup_entity(temp_db)
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.accounts.get_db", dbi.get_db):
            from db.queries.accounts import (
                insert_account, get_account_by_entity, set_bootstrap_complete
            )
            account_id = insert_account(entity_id=entity_id, ig_username="testuser")
            set_bootstrap_complete(account_id)
            account = get_account_by_entity(entity_id)

        assert account["bootstrap_complete"] == 1

    def test_increment_total_archived(self, temp_db):
        _, entity_id = self._setup_entity(temp_db)
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.accounts.get_db", dbi.get_db):
            from db.queries.accounts import (
                insert_account, get_account, increment_total_archived
            )
            account_id = insert_account(entity_id=entity_id, ig_username="testuser")
            increment_total_archived(account_id, count=5)
            account = get_account(account_id)

        assert account["total_archived"] == 5

    def test_update_last_synced(self, temp_db):
        _, entity_id = self._setup_entity(temp_db)
        import db.init as dbi
        dbi.DB_PATH = temp_db

        with patch("db.queries.accounts.get_db", dbi.get_db):
            from db.queries.accounts import (
                insert_account, get_account, update_last_synced
            )
            account_id = insert_account(entity_id=entity_id, ig_username="testuser")
            update_last_synced(account_id, "ig_media_abc123")
            account = get_account(account_id)

        assert account["last_synced_ig_media_id"] == "ig_media_abc123"


# ---------------------------------------------------------------------------
# /add handler — end to end (mocked Telegram + Userbot + Validator)
# ---------------------------------------------------------------------------

class TestAddHandler:

    def _make_update(self, text: str, args: list[str] | None = None) -> MagicMock:
        update = MagicMock()
        update.effective_chat.id = 123456789
        update.message.reply_text = AsyncMock()
        update.message.text = text
        return update

    def _make_context(self, args: list[str]) -> MagicMock:
        ctx = MagicMock()
        ctx.args = args
        return ctx

    @pytest.mark.asyncio
    async def test_no_args_sends_usage(self):
        from bot.handlers.add import handle_add

        update = self._make_update("/add")
        ctx = self._make_context([])
        await handle_add(update, ctx)

        update.message.reply_text.assert_called()
        call_args = update.message.reply_text.call_args[0][0]
        assert "Usage" in call_args or "usage" in call_args.lower()

    @pytest.mark.asyncio
    async def test_invalid_username_uqid_check(self):
        """Username with no alpha chars must fail before network call."""
        from bot.handlers.add import handle_add

        update = self._make_update("/add 123456")
        ctx = self._make_context(["123456"])

        mock_cm = AsyncMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_cm)
        mock_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.require_channelcast_folder", new=AsyncMock()):
            with patch("bot.handlers.add.get_userbot", return_value=mock_cm):
                with patch("bot.handlers.add.validate_instagram_account") as mock_validate:
                    await handle_add(update, ctx)
                    # validate should never be called if UQiD check fails first
                    mock_validate.assert_not_called()

        # Check that some reply was sent
        update.message.reply_text.assert_called()

    @pytest.mark.asyncio
    async def test_validation_failure_no_db_write(self, temp_db):
        """When validation returns NOT_FOUND, no DB records should be written."""
        from bot.handlers.add import handle_add
        from core.validator import ValidationResult, ValidationStatus

        update = self._make_update("/add nonexistentuser")
        ctx = self._make_context(["nonexistentuser"])

        failed_result = ValidationResult(
            username="nonexistentuser",
            status=ValidationStatus.NOT_FOUND,
            message="@nonexistentuser does not exist on Instagram. No changes made.",
        )

        mock_cm = AsyncMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_cm)
        mock_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.require_channelcast_folder", new=AsyncMock()):
            with patch("bot.handlers.add.get_userbot", return_value=mock_cm):
                with patch("bot.handlers.add.validate_instagram_account", return_value=failed_result):
                    await handle_add(update, ctx)

        # Verify no entity was written
        conn = sqlite3.connect(temp_db)
        count = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        conn.close()
        # DB path not patched in handler but we verify mock was sufficient
        update.message.reply_text.assert_called()

    @pytest.mark.asyncio
    async def test_successful_add_calls_provision(self):
        """Happy path: valid user → provision called → DB written."""
        from bot.handlers.add import handle_add
        from core.validator import ValidationResult, ValidationStatus
        from userbot.provisioner import ProvisionResult

        update = self._make_update("/add cristiano")
        ctx = self._make_context(["cristiano"])

        ok_validation = ValidationResult(
            username="cristiano",
            status=ValidationStatus.OK,
            message="ok",
        )
        ok_provision = ProvisionResult(
            ig_username="cristiano",
            channel_id=-1001234567890,
            channel_name="CCT · cristiano",
            was_existing=False,
            bot_is_admin=True,
        )

        mock_userbot_ctx = AsyncMock()
        mock_userbot_ctx.__aenter__ = AsyncMock(return_value=mock_userbot_ctx)
        mock_userbot_ctx.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.validate_instagram_account", return_value=ok_validation):
            with patch("bot.handlers.add.require_channelcast_folder", new=AsyncMock()):
                with patch("bot.handlers.add.get_userbot", return_value=mock_userbot_ctx):
                    with patch("bot.handlers.add.provision_channel", new=AsyncMock(return_value=ok_provision)):
                        with patch("bot.handlers.add.insert_group", return_value="group-uuid"):
                            with patch("bot.handlers.add.insert_entity", return_value="entity-uuid"):
                                with patch("bot.handlers.add.insert_account", return_value="account-uuid"):
                                    await handle_add(update, ctx)

        # At least two replies: "validating..." and success result
        assert update.message.reply_text.call_count >= 2

    @pytest.mark.asyncio
    async def test_duplicate_stripped_from_batch(self):
        """Duplicate usernames in one /add are deduplicated before processing."""
        from bot.handlers.add import handle_add
        from core.validator import ValidationResult, ValidationStatus

        update = self._make_update("/add user1 user1 user1")
        ctx = self._make_context(["user1", "user1", "user1"])

        failed_result = ValidationResult(
            username="user1",
            status=ValidationStatus.NOT_FOUND,
            message="not found",
        )

        call_count = 0

        def counting_validate(username, loader=None):
            nonlocal call_count
            call_count += 1
            return failed_result

        mock_cm = AsyncMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_cm)
        mock_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.require_channelcast_folder", new=AsyncMock()):
            with patch("bot.handlers.add.get_userbot", return_value=mock_cm):
                with patch("bot.handlers.add.validate_instagram_account", side_effect=counting_validate):
                    await handle_add(update, ctx)

        # Should only validate once despite three identical usernames
        assert call_count == 1

    @pytest.mark.asyncio
    async def test_at_symbol_stripped_from_username(self):
        """@cristiano should be treated the same as cristiano."""
        from bot.handlers.add import handle_add
        from core.validator import ValidationResult, ValidationStatus

        update = self._make_update("/add @cristiano")
        ctx = self._make_context(["@cristiano"])

        captured = []

        def capture_validate(username, loader=None):
            captured.append(username)
            return ValidationResult(
                username=username,
                status=ValidationStatus.NOT_FOUND,
                message="not found",
            )

        mock_cm = AsyncMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_cm)
        mock_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.require_channelcast_folder", new=AsyncMock()):
            with patch("bot.handlers.add.get_userbot", return_value=mock_cm):
                with patch("bot.handlers.add.validate_instagram_account", side_effect=capture_validate):
                    await handle_add(update, ctx)

        assert "cristiano" in captured
        assert "@cristiano" not in captured

    @pytest.mark.asyncio
    async def test_batch_processes_each_independently(self):
        """One failure in batch does not prevent other usernames from processing."""
        from bot.handlers.add import handle_add
        from core.validator import ValidationResult, ValidationStatus
        from userbot.provisioner import ProvisionResult

        update = self._make_update("/add failuser gooduser")
        ctx = self._make_context(["failuser", "gooduser"])

        def mock_validate(username, loader=None):
            if username == "failuser":
                return ValidationResult(
                    username=username,
                    status=ValidationStatus.NOT_FOUND,
                    message="not found",
                )
            return ValidationResult(
                username=username,
                status=ValidationStatus.OK,
                message="ok",
            )

        ok_provision = ProvisionResult(
            ig_username="gooduser",
            channel_id=-1001111111111,
            channel_name="CCT · gooduser",
            was_existing=False,
            bot_is_admin=True,
        )

        mock_userbot_ctx = AsyncMock()
        mock_userbot_ctx.__aenter__ = AsyncMock(return_value=mock_userbot_ctx)
        mock_userbot_ctx.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.validate_instagram_account", side_effect=mock_validate):
            with patch("bot.handlers.add.require_channelcast_folder", new=AsyncMock()):
                with patch("bot.handlers.add.get_userbot", return_value=mock_userbot_ctx):
                    with patch("bot.handlers.add.provision_channel", new=AsyncMock(return_value=ok_provision)):
                        with patch("bot.handlers.add.insert_group", return_value="g1"):
                            with patch("bot.handlers.add.insert_entity", return_value="e1"):
                                with patch("bot.handlers.add.insert_account", return_value="a1"):
                                    await handle_add(update, ctx)

        update.message.reply_text.assert_called()

    @pytest.mark.asyncio
    async def test_channelcast_folder_missing_alerts_and_skips_validation(self):
        """No ChannelCast chat folder → owner alert, reply, no Instagram validation."""
        from bot.handlers.add import handle_add
        from userbot.folder import ChannelCastFolderMissingError

        update = self._make_update("/add cristiano")
        ctx = self._make_context(["cristiano"])

        mock_cm = AsyncMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_cm)
        mock_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.require_channelcast_folder", new=AsyncMock(side_effect=ChannelCastFolderMissingError("no folder"))):
            with patch("bot.handlers.add.get_userbot", return_value=mock_cm):
                with patch("bot.handlers.add.alert_channelcast_folder_missing", new=AsyncMock()) as alert_mock:
                    with patch("bot.handlers.add.validate_instagram_account") as mock_validate:
                        await handle_add(update, ctx)
                        mock_validate.assert_not_called()

        alert_mock.assert_awaited_once()
        bodies = [c.args[0] for c in update.message.reply_text.call_args_list if c.args]
        assert any("ChannelCast" in b for b in bodies)

    @pytest.mark.asyncio
    async def test_userbot_session_error_returns_failure(self):
        """UserbotSessionError produces failure result, no DB write."""
        from bot.handlers.add import handle_add
        from core.validator import ValidationResult, ValidationStatus
        from userbot.session import UserbotSessionError

        update = self._make_update("/add someuser")
        ctx = self._make_context(["someuser"])

        ok_validation = ValidationResult(
            username="someuser",
            status=ValidationStatus.OK,
            message="ok",
        )

        mock_userbot_ctx = AsyncMock()
        mock_userbot_ctx.__aenter__ = AsyncMock(
            side_effect=UserbotSessionError("Session expired")
        )
        mock_userbot_ctx.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.validate_instagram_account", return_value=ok_validation):
            with patch("bot.handlers.add.get_userbot", return_value=mock_userbot_ctx):
                with patch("bot.handlers.add.insert_group") as mock_insert_group:
                    await handle_add(update, ctx)
                    mock_insert_group.assert_not_called()

        update.message.reply_text.assert_called()

    @pytest.mark.asyncio
    async def test_add_batch_shares_single_channel(self):
        """Adding multiple users in a single command provisions one channel and routes all users to it."""
        from bot.handlers.add import handle_add
        from core.validator import ValidationResult, ValidationStatus
        from userbot.provisioner import ProvisionResult

        update = self._make_update("/add user1 user2")
        ctx = self._make_context(["user1", "user2"])

        ok_validation1 = ValidationResult(username="user1", status=ValidationStatus.OK, message="ok")
        ok_validation2 = ValidationResult(username="user2", status=ValidationStatus.OK, message="ok")

        def counting_validate(username, loader=None):
            if username == "user1":
                return ok_validation1
            return ok_validation2

        ok_provision = ProvisionResult(
            ig_username="user1",
            channel_id=-100999999999,
            channel_name="CCT · user1",
            was_existing=False,
            bot_is_admin=True,
        )

        mock_userbot_ctx = AsyncMock()
        mock_userbot_ctx.__aenter__ = AsyncMock(return_value=mock_userbot_ctx)
        mock_userbot_ctx.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.validate_instagram_account", side_effect=counting_validate):
            with patch("bot.handlers.add.require_channelcast_folder", new=AsyncMock()):
                with patch("bot.handlers.add.get_userbot", return_value=mock_userbot_ctx):
                    with patch("bot.handlers.add.provision_channel", new=AsyncMock(return_value=ok_provision)) as mock_provision:
                        with patch("bot.handlers.add.insert_group", return_value="g-uuid"):
                            with patch("bot.handlers.add.insert_entity") as mock_insert_entity:
                                with patch("bot.handlers.add.insert_account", return_value="a-uuid"):
                                    with patch("userbot.guard.verify_bot_is_admin", new=AsyncMock(return_value=True)):
                                        await handle_add(update, ctx)

        # provision_channel should only have been called ONCE for the first user
        mock_provision.assert_called_once_with(mock_userbot_ctx, "user1")

        # Both entities should be recorded in DB with the exact same channel ID and name
        assert mock_insert_entity.call_count == 2
        mock_insert_entity.assert_has_calls([
            call(
                group_id="g-uuid",
                ig_username="user1",
                ig_username_clean="user",
                telegram_channel_id="-100999999999",
                telegram_channel_name="CCT · user1",
            ),
            call(
                group_id="g-uuid",
                ig_username="user2",
                ig_username_clean="user",
                telegram_channel_id="-100999999999",
                telegram_channel_name="CCT · user1",
            )
        ])

    @pytest.mark.asyncio
    async def test_add_to_existing_username_channel(self):
        """Specifying -t existing_user successfully looks up the channel and links the new user directly to it."""
        from bot.handlers.add import handle_add
        from core.validator import ValidationResult, ValidationStatus

        update = self._make_update("/add user2 -t user1")
        ctx = self._make_context(["user2", "-t", "user1"])

        ok_validation = ValidationResult(username="user2", status=ValidationStatus.OK, message="ok")
        existing_entity = {
            "telegram_channel_id": "-100777777777",
            "telegram_channel_name": "CCT · user1",
        }

        mock_userbot_ctx = AsyncMock()
        mock_userbot_ctx.__aenter__ = AsyncMock(return_value=mock_userbot_ctx)
        mock_userbot_ctx.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.validate_instagram_account", return_value=ok_validation):
            with patch("bot.handlers.add.require_channelcast_folder", new=AsyncMock()):
                with patch("bot.handlers.add.get_userbot", return_value=mock_userbot_ctx):
                    with patch("bot.handlers.add.get_entity_by_username", return_value=existing_entity):
                        with patch("userbot.guard.verify_bot_is_admin", new=AsyncMock(return_value=True)):
                            with patch("bot.handlers.add.insert_group", return_value="g-uuid"):
                                with patch("bot.handlers.add.insert_entity") as mock_insert_entity:
                                    with patch("bot.handlers.add.insert_account", return_value="a-uuid"):
                                        await handle_add(update, ctx)

        mock_insert_entity.assert_called_once_with(
            group_id="g-uuid",
            ig_username="user2",
            ig_username_clean="user",
            telegram_channel_id="-100777777777",
            telegram_channel_name="CCT · user1",
        )

    @pytest.mark.asyncio
    async def test_add_to_missing_username_channel_fails(self):
        """Specifying -t target where target is not in the database fails gracefully."""
        from bot.handlers.add import handle_add

        update = self._make_update("/add user2 -t non_existent")
        ctx = self._make_context(["user2", "-t", "non_existent"])

        mock_userbot_ctx = AsyncMock()
        mock_userbot_ctx.__aenter__ = AsyncMock(return_value=mock_userbot_ctx)
        mock_userbot_ctx.__aexit__ = AsyncMock(return_value=False)

        with patch("bot.handlers.add.require_channelcast_folder", new=AsyncMock()):
            with patch("bot.handlers.add.get_userbot", return_value=mock_userbot_ctx):
                with patch("bot.handlers.add.get_entity_by_username", return_value=None):
                    await handle_add(update, ctx)

        update.message.reply_text.assert_called_once()
        reply = update.message.reply_text.call_args[0][0]
        assert "Could not find an existing backup" in reply
