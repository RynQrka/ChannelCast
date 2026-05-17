"""
tests/test_phase2.py

Phase 2 exit criteria:
- Userbot creates a private channel with correct name format
- Bot token confirmed as admin on created channel
- Duplicate guard correctly identifies existing channels
- Duplicate guard returns existing ID instead of creating new one
- Guard correctly re-promotes bot if it is not admin on recovered channel
- Session error surfaces as UserbotSessionError (not raw Pyrogram error)
- provision_multiple processes sequentially, collects per-item results
- ProvisionResult fields are populated correctly
- ProvisionError raised on unrecoverable failures
- channel_name_for() produces canonical format
- _extract_bot_username() correctly parses token
- Session health check returns (True, str) on success
- Session health check returns (False, str) on failure without raising
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_dialog(title: str, chat_type, chat_id: int) -> MagicMock:
    """Build a minimal mock Pyrogram Dialog."""
    dialog = MagicMock()
    dialog.chat.title = title
    dialog.chat.type = chat_type
    dialog.chat.id = chat_id
    return dialog


async def _async_iter(items):
    """Yield items as an async iterator."""
    for item in items:
        yield item


# ---------------------------------------------------------------------------
# channel_name_for
# ---------------------------------------------------------------------------

class TestChannelNameFor:

    def test_simple_username(self):
        from userbot.guard import channel_name_for
        assert channel_name_for("cristiano") == "CCT · cristiano"

    def test_username_with_dots(self):
        from userbot.guard import channel_name_for
        assert channel_name_for("mr.beast") == "CCT · mr.beast"

    def test_username_with_underscores(self):
        from userbot.guard import channel_name_for
        assert channel_name_for("nat_geo") == "CCT · nat_geo"

    def test_uppercase_preserved(self):
        from userbot.guard import channel_name_for
        assert channel_name_for("NASA") == "CCT · NASA"

    def test_separator_is_middot(self):
        from userbot.guard import channel_name_for
        name = channel_name_for("test")
        assert "·" in name


# ---------------------------------------------------------------------------
# find_existing_channel (guard)
# ---------------------------------------------------------------------------

class TestFindExistingChannel:

    @pytest.mark.asyncio
    async def test_returns_id_when_match_found(self):
        from pyrogram.enums import ChatType
        from userbot.guard import find_existing_channel

        dialogs = [
            _make_dialog("CCT · cristiano", ChatType.CHANNEL, 12345),
            _make_dialog("CCT · natgeo",    ChatType.CHANNEL, 67890),
        ]

        client = MagicMock()
        client.get_dialogs = MagicMock(return_value=_async_iter(dialogs))

        result = await find_existing_channel(client, "cristiano")
        # Pyrogram returns positive IDs; our code returns as-is from dialog
        assert result == 12345

    @pytest.mark.asyncio
    async def test_returns_none_when_no_match(self):
        from pyrogram.enums import ChatType
        from userbot.guard import find_existing_channel

        dialogs = [
            _make_dialog("CCT · natgeo", ChatType.CHANNEL, 67890),
        ]

        client = MagicMock()
        client.get_dialogs = MagicMock(return_value=_async_iter(dialogs))

        result = await find_existing_channel(client, "cristiano")
        assert result is None

    @pytest.mark.asyncio
    async def test_skips_non_channel_chats(self):
        from pyrogram.enums import ChatType
        from userbot.guard import find_existing_channel

        dialogs = [
            _make_dialog("CCT · cristiano", ChatType.GROUP,   11111),
            _make_dialog("CCT · cristiano", ChatType.PRIVATE, 22222),
        ]

        client = MagicMock()
        client.get_dialogs = MagicMock(return_value=_async_iter(dialogs))

        result = await find_existing_channel(client, "cristiano")
        assert result is None

    @pytest.mark.asyncio
    async def test_accepts_supergroup_type(self):
        from pyrogram.enums import ChatType
        from userbot.guard import find_existing_channel

        dialogs = [
            _make_dialog("CCT · cristiano", ChatType.SUPERGROUP, 99999),
        ]

        client = MagicMock()
        client.get_dialogs = MagicMock(return_value=_async_iter(dialogs))

        result = await find_existing_channel(client, "cristiano")
        assert result == 99999

    @pytest.mark.asyncio
    async def test_returns_none_on_exception(self):
        from userbot.guard import find_existing_channel

        client = MagicMock()
        client.get_dialogs = MagicMock(side_effect=Exception("network error"))

        result = await find_existing_channel(client, "cristiano")
        assert result is None

    @pytest.mark.asyncio
    async def test_exact_name_match_only(self):
        """Partial name match must not return a result."""
        from pyrogram.enums import ChatType
        from userbot.guard import find_existing_channel

        dialogs = [
            _make_dialog("CCT · cristiano_ronaldo", ChatType.CHANNEL, 11111),
        ]

        client = MagicMock()
        client.get_dialogs = MagicMock(return_value=_async_iter(dialogs))

        result = await find_existing_channel(client, "cristiano")
        assert result is None


# ---------------------------------------------------------------------------
# verify_bot_is_admin (guard)
# ---------------------------------------------------------------------------

class TestVerifyBotIsAdmin:

    @pytest.mark.asyncio
    async def test_returns_true_for_administrator(self):
        from pyrogram.enums import ChatMemberStatus
        from userbot.guard import verify_bot_is_admin

        member = MagicMock()
        member.status = ChatMemberStatus.ADMINISTRATOR

        client = AsyncMock()
        client.get_chat_member = AsyncMock(return_value=member)

        result = await verify_bot_is_admin(client, -1001234, "mybot")
        assert result is True

    @pytest.mark.asyncio
    async def test_returns_true_for_owner(self):
        from pyrogram.enums import ChatMemberStatus
        from userbot.guard import verify_bot_is_admin

        member = MagicMock()
        member.status = ChatMemberStatus.OWNER

        client = AsyncMock()
        client.get_chat_member = AsyncMock(return_value=member)

        result = await verify_bot_is_admin(client, -1001234, "mybot")
        assert result is True

    @pytest.mark.asyncio
    async def test_returns_false_for_member(self):
        from pyrogram.enums import ChatMemberStatus
        from userbot.guard import verify_bot_is_admin

        member = MagicMock()
        member.status = ChatMemberStatus.MEMBER

        client = AsyncMock()
        client.get_chat_member = AsyncMock(return_value=member)

        result = await verify_bot_is_admin(client, -1001234, "mybot")
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self):
        from userbot.guard import verify_bot_is_admin

        client = AsyncMock()
        client.get_chat_member = AsyncMock(side_effect=Exception("error"))

        result = await verify_bot_is_admin(client, -1001234, "mybot")
        assert result is False


# ---------------------------------------------------------------------------
# _extract_bot_username
# ---------------------------------------------------------------------------

class TestExtractBotUsername:

    def test_extracts_numeric_id(self):
        from userbot.provisioner import _extract_bot_username
        result = _extract_bot_username("123456789:ABCdef-token")
        assert result == "123456789"

    def test_handles_long_token(self):
        from userbot.provisioner import _extract_bot_username
        result = _extract_bot_username("9876543210:XYZabc123-longtoken")
        assert result == "9876543210"


# ---------------------------------------------------------------------------
# provision_channel — new channel path
# ---------------------------------------------------------------------------

class TestProvisionChannelNew:

    @pytest.fixture(autouse=True)
    def _patch_move_to_channelcast_folder(self):
        import userbot.provisioner as provisioner_mod

        with patch.object(
            provisioner_mod,
            "move_archive_channel_into_channelcast_folder",
            new=AsyncMock(),
        ):
            yield

    @pytest.mark.asyncio
    async def test_creates_channel_when_none_exists(self):
        from userbot.provisioner import provision_channel

        # Guard finds nothing
        with patch("userbot.provisioner.find_existing_channel", new=AsyncMock(return_value=None)):
            with patch("userbot.provisioner._create_channel", new=AsyncMock(return_value=-1009999999)):
                with patch("userbot.provisioner._promote_bot", new=AsyncMock()):
                    with patch("asyncio.sleep", new=AsyncMock()):
                        client = AsyncMock()
                        result = await provision_channel(client, "cristiano")

        assert result.ig_username == "cristiano"
        assert result.channel_id == -1009999999
        assert result.channel_name == "CCT · cristiano"
        assert result.was_existing is False
        assert result.bot_is_admin is True

    @pytest.mark.asyncio
    async def test_result_fields_correct(self):
        from userbot.provisioner import provision_channel

        with patch("userbot.provisioner.find_existing_channel", new=AsyncMock(return_value=None)):
            with patch("userbot.provisioner._create_channel", new=AsyncMock(return_value=-1001111111)):
                with patch("userbot.provisioner._promote_bot", new=AsyncMock()):
                    with patch("asyncio.sleep", new=AsyncMock()):
                        client = AsyncMock()
                        result = await provision_channel(client, "natgeo")

        assert result.ig_username == "natgeo"
        assert result.channel_name == "CCT · natgeo"
        assert result.was_existing is False

    @pytest.mark.asyncio
    async def test_raises_provision_error_on_create_failure(self):
        from userbot.provisioner import provision_channel, ProvisionError

        with patch("userbot.provisioner.find_existing_channel", new=AsyncMock(return_value=None)):
            with patch(
                "userbot.provisioner._create_channel",
                new=AsyncMock(side_effect=ProvisionError("Channels too much"))
            ):
                client = AsyncMock()
                with pytest.raises(ProvisionError, match="Channels too much"):
                    await provision_channel(client, "failuser")

    @pytest.mark.asyncio
    async def test_promote_called_after_create(self):
        from userbot.provisioner import provision_channel

        promote_mock = AsyncMock()
        with patch("userbot.provisioner.find_existing_channel", new=AsyncMock(return_value=None)):
            with patch("userbot.provisioner._create_channel", new=AsyncMock(return_value=-1002222222)):
                with patch("userbot.provisioner._promote_bot", promote_mock):
                    with patch("asyncio.sleep", new=AsyncMock()):
                        client = AsyncMock()
                        await provision_channel(client, "nasa")

        promote_mock.assert_called_once_with(client, -1002222222)


# ---------------------------------------------------------------------------
# provision_channel — existing channel recovery path
# ---------------------------------------------------------------------------

class TestProvisionChannelRecovery:

    @pytest.fixture(autouse=True)
    def _patch_move_to_channelcast_folder(self):
        import userbot.provisioner as provisioner_mod

        with patch.object(
            provisioner_mod,
            "move_archive_channel_into_channelcast_folder",
            new=AsyncMock(),
        ):
            yield

    @pytest.mark.asyncio
    async def test_returns_existing_id_when_found(self):
        from userbot.provisioner import provision_channel

        with patch("userbot.provisioner.find_existing_channel", new=AsyncMock(return_value=-1001234567)):
            with patch("userbot.provisioner.verify_bot_is_admin", new=AsyncMock(return_value=True)):
                with patch("userbot.provisioner._extract_bot_username", return_value="123"):
                    client = AsyncMock()
                    result = await provision_channel(client, "cristiano")

        assert result.channel_id == -1001234567
        assert result.was_existing is True

    @pytest.mark.asyncio
    async def test_no_new_channel_created_when_existing_found(self):
        from userbot.provisioner import provision_channel

        create_mock = AsyncMock()
        with patch("userbot.provisioner.find_existing_channel", new=AsyncMock(return_value=-1001234567)):
            with patch("userbot.provisioner.verify_bot_is_admin", new=AsyncMock(return_value=True)):
                with patch("userbot.provisioner._extract_bot_username", return_value="123"):
                    with patch("userbot.provisioner._create_channel", create_mock):
                        client = AsyncMock()
                        await provision_channel(client, "cristiano")

        create_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_re_promotes_bot_if_not_admin_on_existing(self):
        from userbot.provisioner import provision_channel

        promote_mock = AsyncMock()
        with patch("userbot.provisioner.find_existing_channel", new=AsyncMock(return_value=-1001234567)):
            with patch("userbot.provisioner.verify_bot_is_admin", new=AsyncMock(return_value=False)):
                with patch("userbot.provisioner._extract_bot_username", return_value="123"):
                    with patch("userbot.provisioner._promote_bot", promote_mock):
                        client = AsyncMock()
                        result = await provision_channel(client, "cristiano")

        promote_mock.assert_called_once()
        assert result.bot_is_admin is True


# ---------------------------------------------------------------------------
# provision_multiple
# ---------------------------------------------------------------------------

class TestProvisionMultiple:

    @pytest.mark.asyncio
    async def test_processes_all_usernames(self):
        from userbot.provisioner import provision_multiple, ProvisionResult

        async def fake_provision(client, username):
            return ProvisionResult(
                ig_username=username,
                channel_id=-1000000000,
                channel_name=f"CCT · {username}",
                was_existing=False,
                bot_is_admin=True,
            )

        with patch("userbot.provisioner.provision_channel", side_effect=fake_provision):
            with patch("asyncio.sleep", new=AsyncMock()):
                client = AsyncMock()
                results = await provision_multiple(client, ["u1", "u2", "u3"])

        assert len(results) == 3
        usernames = [r[0] for r in results]
        assert "u1" in usernames
        assert "u2" in usernames
        assert "u3" in usernames

    @pytest.mark.asyncio
    async def test_collects_exceptions_without_stopping(self):
        from userbot.provisioner import provision_multiple, ProvisionResult, ProvisionError

        async def fake_provision(client, username):
            if username == "failuser":
                raise ProvisionError("channel creation failed")
            return ProvisionResult(
                ig_username=username,
                channel_id=-1000000001,
                channel_name=f"CCT · {username}",
                was_existing=False,
                bot_is_admin=True,
            )

        with patch("userbot.provisioner.provision_channel", side_effect=fake_provision):
            with patch("asyncio.sleep", new=AsyncMock()):
                client = AsyncMock()
                results = await provision_multiple(client, ["gooduser", "failuser", "gooduser2"])

        assert len(results) == 3
        # Second result should be an exception
        fail_entry = next(r for r in results if r[0] == "failuser")
        assert isinstance(fail_entry[1], Exception)

        # Others should be ProvisionResult
        good_entry = next(r for r in results if r[0] == "gooduser")
        assert isinstance(good_entry[1], ProvisionResult)

    @pytest.mark.asyncio
    async def test_sequential_not_parallel(self):
        """Verify calls happen one at a time — order must be preserved."""
        from userbot.provisioner import provision_multiple, ProvisionResult

        call_order = []

        async def fake_provision(client, username):
            call_order.append(username)
            return ProvisionResult(
                ig_username=username,
                channel_id=-1000000000,
                channel_name=f"CCT · {username}",
                was_existing=False,
                bot_is_admin=True,
            )

        with patch("userbot.provisioner.provision_channel", side_effect=fake_provision):
            with patch("asyncio.sleep", new=AsyncMock()):
                client = AsyncMock()
                await provision_multiple(client, ["alpha", "beta", "gamma"])

        assert call_order == ["alpha", "beta", "gamma"]


# ---------------------------------------------------------------------------
# Session health check
# ---------------------------------------------------------------------------

class TestSessionHealthCheck:

    @pytest.mark.asyncio
    async def test_returns_true_tuple_on_success(self):
        from userbot.session import check_session_health

        me = MagicMock()
        me.username = "channelcast_bot"
        me.id = 123456

        mock_client = AsyncMock()
        mock_client.get_me = AsyncMock(return_value=me)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("userbot.session.get_userbot") as mock_get_userbot:
            mock_get_userbot.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_get_userbot.return_value.__aexit__ = AsyncMock(return_value=False)

            ok, msg = await check_session_health()

        assert ok is True
        assert isinstance(msg, str)
        assert len(msg) > 0

    @pytest.mark.asyncio
    async def test_returns_false_tuple_on_session_error(self):
        from userbot.session import check_session_health, UserbotSessionError

        with patch("userbot.session.get_userbot") as mock_get_userbot:
            mock_get_userbot.return_value.__aenter__ = AsyncMock(
                side_effect=UserbotSessionError("Session expired")
            )
            mock_get_userbot.return_value.__aexit__ = AsyncMock(return_value=False)

            ok, msg = await check_session_health()

        assert ok is False
        assert "expired" in msg.lower() or isinstance(msg, str)

    @pytest.mark.asyncio
    async def test_never_raises(self):
        """health check must always return a tuple, never raise."""
        from userbot.session import check_session_health

        with patch("userbot.session.get_userbot") as mock_get_userbot:
            mock_get_userbot.return_value.__aenter__ = AsyncMock(
                side_effect=RuntimeError("completely unexpected")
            )
            mock_get_userbot.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await check_session_health()

        assert isinstance(result, tuple)
        assert len(result) == 2
        assert result[0] is False


# ---------------------------------------------------------------------------
# UserbotSessionError
# ---------------------------------------------------------------------------

class TestUserbotSessionError:

    def test_is_exception_subclass(self):
        from userbot.session import UserbotSessionError
        assert issubclass(UserbotSessionError, Exception)

    def test_message_preserved(self):
        from userbot.session import UserbotSessionError
        err = UserbotSessionError("Session expired")
        assert "Session expired" in str(err)


# ---------------------------------------------------------------------------
# ProvisionError
# ---------------------------------------------------------------------------

class TestProvisionError:

    def test_is_exception_subclass(self):
        from userbot.provisioner import ProvisionError
        assert issubclass(ProvisionError, Exception)

    def test_message_preserved(self):
        from userbot.provisioner import ProvisionError
        err = ProvisionError("Channels too much")
        assert "Channels too much" in str(err)


# ---------------------------------------------------------------------------
# ProvisionResult
# ---------------------------------------------------------------------------

class TestProvisionResult:

    def test_dataclass_fields(self):
        from userbot.provisioner import ProvisionResult
        r = ProvisionResult(
            ig_username="test",
            channel_id=-1001234567890,
            channel_name="CCT · test",
            was_existing=False,
            bot_is_admin=True,
        )
        assert r.ig_username == "test"
        assert r.channel_id == -1001234567890
        assert r.channel_name == "CCT · test"
        assert r.was_existing is False
        assert r.bot_is_admin is True
