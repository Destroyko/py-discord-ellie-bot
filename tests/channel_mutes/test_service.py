"""Tests for ChannelMuteService critical paths."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from core.config_loader import AppConfig
from core.exceptions import DuplicateMuteError
from database.models import ChannelMute
from modules.channel_mutes.mute_scope import MuteScope
from modules.channel_mutes.permissions_bits import (
    CREATE_PUBLIC_THREADS_BIT,
    SEND_MESSAGES_BIT,
    SEND_MESSAGES_IN_THREADS_BIT,
    SNAPSHOT_KEY_APPLIED,
    SNAPSHOT_KEY_CREATE_PUBLIC_THREADS,
    SNAPSHOT_KEY_SEND_MESSAGES,
    SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS,
    applied_bit_pairs,
    scope_bit_pairs,
)
from modules.channel_mutes.repository import ChannelMuteRepository
from modules.channel_mutes.service import ChannelMuteService, KeyedLocks, UnmuteSource
from modules.channel_mutes.unmute_outcome import UnmuteOutcome
from modules.channel_mutes.user_presence import UserPresence
from tests.conftest import (
    make_forum_channel,
    make_member,
    make_text_channel,
    overwrite_with_deny,
    overwrite_with_thread_deny,
    overwrite_without_deny,
    sample_mute,
)


@pytest.fixture
def config(app_config: AppConfig) -> AppConfig:
    return app_config


@pytest.fixture
def bot() -> MagicMock:
    return MagicMock(spec=discord.Client)


@pytest.fixture
def overwrite_mgr() -> MagicMock:
    async def _apply(
        _channel: object,
        _member: object,
        scope: MuteScope,
        **_k: object,
    ) -> list:
        return list(scope_bit_pairs(scope))

    mgr = MagicMock()
    mgr.read_scope_state = MagicMock(return_value={SNAPSHOT_KEY_SEND_MESSAGES: None})
    mgr.apply_mute = AsyncMock(side_effect=_apply)
    mgr.revert_mute = AsyncMock()
    mgr.rollback_after_failed_db = AsyncMock()
    mgr.revert_mute_by_user_id = AsyncMock()
    return mgr


@pytest.fixture
def dm() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def mod_notifier() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def audit() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def service(
    bot: MagicMock,
    config: AppConfig,
    mute_repo: ChannelMuteRepository,
    overwrite_mgr: MagicMock,
    dm: AsyncMock,
    mod_notifier: AsyncMock,
    audit: AsyncMock,
) -> ChannelMuteService:
    svc = ChannelMuteService(
        bot,
        config,
        mute_repo,
        overwrite_manager=overwrite_mgr,
        dm_notifier=dm,
        moderator_notifier=mod_notifier,
        audit_log=audit,
    )
    svc.set_scheduler_hooks(
        on_scheduled=AsyncMock(),
        on_cancelled=AsyncMock(),
    )
    return svc


def _guild_and_channel() -> tuple[MagicMock, MagicMock]:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.name = "Test Guild"
    channel = make_text_channel(channel_id=400, guild_id=100)
    channel.guild = guild
    channel.overwrites_for = MagicMock(return_value=overwrite_without_deny())
    guild.get_channel = MagicMock(return_value=channel)
    return guild, channel


class TestMuteChannelNew:
    async def test_order_snapshot_apply_insert_schedule(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))
        calls: list[str] = []

        def track_read(*_a: object, **_k: object) -> dict:
            calls.append("snapshot")
            return {SNAPSHOT_KEY_SEND_MESSAGES: None}

        async def track_apply(*_a: object, **_k: object) -> list:
            calls.append("apply")
            return [(SNAPSHOT_KEY_SEND_MESSAGES, SEND_MESSAGES_BIT)]

        overwrite_mgr.read_scope_state = track_read
        overwrite_mgr.apply_mute = track_apply

        async def track_schedule(mute_id: int, _exp: datetime) -> None:
            calls.append(f"schedule:{mute_id}")

        service._on_scheduled = track_schedule

        saved, extended = await service.mute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=1),
            duration_text="1h",
            reason="spam",
            scope=MuteScope.CHAT_ONLY,
        )

        assert extended is False
        assert saved.id is not None
        assert saved.scope is MuteScope.CHAT_ONLY
        assert calls == ["snapshot", "apply", f"schedule:{saved.id}"]

    async def test_rollback_on_db_failure(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))
        snapshot = {SNAPSHOT_KEY_SEND_MESSAGES: True}

        overwrite_mgr.read_scope_state = MagicMock(return_value=snapshot)

        def failing_insert(_mute: ChannelMute) -> ChannelMute:
            raise RuntimeError("db down")

        mute_repo.insert = failing_insert  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="db down"):
            await service.mute_channel(
                guild=guild,
                channel=channel,
                target=target,
                moderator=mod,
                duration_delta=timedelta(hours=1),
                duration_text="1h",
                reason=None,
            )

        overwrite_mgr.rollback_after_failed_db.assert_awaited_once()
        call = overwrite_mgr.rollback_after_failed_db.await_args
        assert call.args[0] is channel
        assert call.args[1] is target
        assert call.args[3] == [(SNAPSHOT_KEY_SEND_MESSAGES, SEND_MESSAGES_BIT)]
        assert SNAPSHOT_KEY_APPLIED in call.args[2]


class TestMuteChannelAdoptManual:
    async def test_adopt_chat_deny_skips_apply_and_uses_null_snapshot(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))
        channel.overwrites_for = MagicMock(return_value=overwrite_with_deny())

        saved, extended = await service.mute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=1),
            duration_text="1h",
            reason="manual adopt",
            scope=MuteScope.CHAT_ONLY,
        )

        assert extended is False
        assert saved.overwrite_snapshot == {SNAPSHOT_KEY_SEND_MESSAGES: None}
        overwrite_mgr.read_scope_state.assert_not_called()
        overwrite_mgr.apply_mute.assert_not_awaited()
        service._on_scheduled.assert_awaited()  # type: ignore[attr-defined]

    async def test_adopt_thread_deny_skips_apply_and_uses_null_snapshot(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))
        channel.overwrites_for = MagicMock(return_value=overwrite_with_thread_deny())

        saved, extended = await service.mute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=2),
            duration_text="2h",
            reason=None,
            scope=MuteScope.THREADS_ONLY,
        )

        assert extended is False
        assert saved.overwrite_snapshot == {
            SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS: None,
        }
        overwrite_mgr.apply_mute.assert_not_awaited()

    async def test_adopt_partial_scope_applies_missing_bits(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))
        channel.overwrites_for = MagicMock(return_value=overwrite_with_deny())

        await service.mute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=1),
            duration_text="1h",
            reason=None,
            scope=MuteScope.CHAT_AND_THREADS,
        )

        overwrite_mgr.apply_mute.assert_awaited_once_with(
            channel, target, MuteScope.CHAT_AND_THREADS
        )

    async def test_adopt_db_failure_does_not_rollback_manual_deny(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))
        channel.overwrites_for = MagicMock(return_value=overwrite_with_deny())

        def failing_insert(_mute: ChannelMute) -> ChannelMute:
            raise RuntimeError("db down")

        mute_repo.insert = failing_insert  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="db down"):
            await service.mute_channel(
                guild=guild,
                channel=channel,
                target=target,
                moderator=mod,
                duration_delta=timedelta(hours=1),
                duration_text="1h",
                reason=None,
                scope=MuteScope.CHAT_ONLY,
            )

        overwrite_mgr.rollback_after_failed_db.assert_not_awaited()

    async def test_adopted_mute_unmute_clears_deny(
        self,
        service: ChannelMuteService,
        mute_repo: ChannelMuteRepository,
        overwrite_mgr: MagicMock,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))
        channel.overwrites_for = MagicMock(return_value=overwrite_with_thread_deny())

        saved, _ = await service.mute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=1),
            duration_text="1h",
            reason=None,
            scope=MuteScope.THREADS_ONLY,
        )

        result = await service.unmute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=mod,
            scope=MuteScope.THREADS_ONLY,
            source=UnmuteSource.MANUAL,
        )

        assert result is True
        assert mute_repo.get_by_id(saved.id) is None
        overwrite_mgr.revert_mute.assert_awaited_once()
        snapshot = overwrite_mgr.revert_mute.await_args.args[2]
        assert snapshot == {SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS: None}


class TestMuteChannelExtend:
    async def test_extend_skips_discord_overwrite(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))
        existing = mute_repo.insert(
            sample_mute(mute_id=None, snapshot={SNAPSHOT_KEY_SEND_MESSAGES: False})
        )

        saved, extended = await service.mute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=3),
            duration_text="3h",
            reason="more",
            scope=MuteScope.CHAT_ONLY,
        )

        assert extended is True
        assert saved.id == existing.id
        overwrite_mgr.read_scope_state.assert_not_called()
        overwrite_mgr.apply_mute.assert_not_awaited()
        service._on_cancelled.assert_awaited_once_with(existing.id)  # type: ignore[attr-defined]
        service._on_scheduled.assert_awaited()  # type: ignore[attr-defined]


class TestUnmuteChannel:
    async def test_no_db_record_returns_false(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        channel.overwrites_for = MagicMock(return_value=overwrite_without_deny())
        result = await service.unmute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=make_member(member_id=60),
            scope=MuteScope.CHAT_ONLY,
            source=UnmuteSource.MANUAL,
        )
        assert result is False
        overwrite_mgr.revert_mute.assert_not_awaited()

    async def test_db_without_deny_manual_true(
        self,
        service: ChannelMuteService,
        mute_repo: ChannelMuteRepository,
        overwrite_mgr: MagicMock,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        saved = mute_repo.insert(sample_mute(mute_id=None))
        channel.overwrites_for = MagicMock(return_value=overwrite_without_deny())

        result = await service.unmute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=make_member(member_id=60),
            scope=MuteScope.CHAT_ONLY,
            source=UnmuteSource.MANUAL,
        )

        assert result is True
        assert mute_repo.get_by_id(saved.id) is None
        overwrite_mgr.revert_mute.assert_not_awaited()
        service._on_cancelled.assert_awaited_once_with(saved.id)  # type: ignore[attr-defined]

    async def test_full_unmute_with_deny(
        self,
        service: ChannelMuteService,
        mute_repo: ChannelMuteRepository,
        overwrite_mgr: MagicMock,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        saved = mute_repo.insert(
            sample_mute(mute_id=None, snapshot={SNAPSHOT_KEY_SEND_MESSAGES: None})
        )
        channel.overwrites_for = MagicMock(return_value=overwrite_with_deny())

        result = await service.unmute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=make_member(member_id=60),
            scope=MuteScope.CHAT_ONLY,
            source=UnmuteSource.MANUAL,
        )

        assert result is True
        assert mute_repo.get_by_id(saved.id) is None
        overwrite_mgr.revert_mute.assert_awaited_once()

    async def test_reapply_mute_on_db_delete_failure(
        self,
        service: ChannelMuteService,
        mute_repo: ChannelMuteRepository,
        overwrite_mgr: MagicMock,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mute_repo.insert(sample_mute(mute_id=None))
        channel.overwrites_for = MagicMock(return_value=overwrite_with_deny())

        original_delete = mute_repo.delete

        def failing_delete(_mute_id: int) -> None:
            raise RuntimeError("delete failed")

        mute_repo.delete = failing_delete  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="delete failed"):
            await service.unmute_channel(
                guild=guild,
                channel=channel,
                target=target,
                moderator=make_member(member_id=60),
                scope=MuteScope.CHAT_ONLY,
                source=UnmuteSource.MANUAL,
            )

        overwrite_mgr.apply_mute.assert_awaited_once_with(
            channel, target, MuteScope.CHAT_ONLY
        )
        mute_repo.delete = original_delete  # type: ignore[method-assign]


class TestScopeIndependence:
    async def test_chat_and_threads_independent_records(
        self,
        service: ChannelMuteService,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))

        chat_mute, _ = await service.mute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=1),
            duration_text="1h",
            reason=None,
            scope=MuteScope.CHAT_ONLY,
        )
        threads_mute, _ = await service.mute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=5),
            duration_text="5h",
            reason=None,
            scope=MuteScope.THREADS_ONLY,
        )

        assert chat_mute.id != threads_mute.id
        assert mute_repo.get_by_keys(100, 400, 50, MuteScope.CHAT_ONLY) is not None
        assert mute_repo.get_by_keys(100, 400, 50, MuteScope.THREADS_ONLY) is not None

    async def test_unmute_chat_keeps_threads_and_reverts_only_chat_bit(
        self,
        service: ChannelMuteService,
        mute_repo: ChannelMuteRepository,
        overwrite_mgr: MagicMock,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mute_repo.insert(
            sample_mute(
                mute_id=None,
                scope=MuteScope.THREADS_ONLY,
                snapshot={"send_messages_in_threads": None},
            )
        )
        mute_repo.insert(
            sample_mute(
                mute_id=None,
                scope=MuteScope.CHAT_ONLY,
                snapshot={SNAPSHOT_KEY_SEND_MESSAGES: None},
            )
        )
        channel.overwrites_for = MagicMock(return_value=overwrite_with_deny())

        result = await service.unmute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=make_member(member_id=60),
            scope=MuteScope.CHAT_ONLY,
            source=UnmuteSource.MANUAL,
        )

        assert result is True
        assert mute_repo.get_by_keys(100, 400, 50, MuteScope.CHAT_ONLY) is None
        assert mute_repo.get_by_keys(100, 400, 50, MuteScope.THREADS_ONLY) is not None
        overwrite_mgr.revert_mute.assert_awaited_once()
        pairs = overwrite_mgr.revert_mute.await_args.args[3]
        assert pairs == [(SNAPSHOT_KEY_SEND_MESSAGES, SEND_MESSAGES_BIT)]


class TestUnmuteById:
    async def test_record_gone(self, service: ChannelMuteService) -> None:
        assert await service.unmute_by_id(99999) == UnmuteOutcome.RECORD_GONE

    async def test_not_yet_expired_left_guild(
        self,
        service: ChannelMuteService,
        mute_repo: ChannelMuteRepository,
        bot: MagicMock,
    ) -> None:
        saved = mute_repo.insert(
            sample_mute(mute_id=None, expire_in=timedelta(hours=5))
        )
        assert saved.id is not None
        guild = MagicMock(spec=discord.Guild)
        guild.id = 100
        channel = make_text_channel()
        bot.get_guild = MagicMock(return_value=guild)
        guild.get_channel = MagicMock(return_value=channel)

        with patch(
            "modules.channel_mutes.service.resolve_user_presence",
            new_callable=AsyncMock,
            return_value=(UserPresence.LEFT_GUILD, None),
        ):
            outcome = await service.unmute_by_id(saved.id)

        assert outcome == UnmuteOutcome.NOT_YET_EXPIRED

    async def test_deleted_user_cleanup(
        self,
        service: ChannelMuteService,
        mute_repo: ChannelMuteRepository,
        bot: MagicMock,
        overwrite_mgr: MagicMock,
    ) -> None:
        saved = mute_repo.insert(sample_mute(mute_id=None))
        assert saved.id is not None
        guild = MagicMock(spec=discord.Guild)
        guild.id = 100
        channel = make_text_channel()
        channel.overwrites_for = MagicMock(return_value=overwrite_with_deny())
        bot.get_guild = MagicMock(return_value=guild)
        guild.get_channel = MagicMock(return_value=channel)

        with patch(
            "modules.channel_mutes.service.resolve_user_presence",
            new_callable=AsyncMock,
            return_value=(UserPresence.DELETED, None),
        ):
            outcome = await service.unmute_by_id(saved.id)

        assert outcome == UnmuteOutcome.DELETED_USER
        assert mute_repo.get_by_id(saved.id) is None
        overwrite_mgr.revert_mute_by_user_id.assert_awaited()


class TestUnmuteRecordsBatch:
    def _dual_scope_overwrite(self) -> discord.PermissionOverwrite:
        return discord.PermissionOverwrite.from_pair(
            discord.Permissions.none(),
            discord.Permissions(SEND_MESSAGES_BIT | SEND_MESSAGES_IN_THREADS_BIT),
        )

    async def test_same_channel_both_scopes_one_dm_with_chat_and_threads(
        self,
        service: ChannelMuteService,
        mute_repo: ChannelMuteRepository,
        dm: AsyncMock,
        mod_notifier: AsyncMock,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        moderator = make_member(member_id=60)
        mute_repo.insert(sample_mute(mute_id=None, scope=MuteScope.CHAT_ONLY))
        mute_repo.insert(
            sample_mute(
                mute_id=None,
                scope=MuteScope.THREADS_ONLY,
                snapshot={SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS: None},
            )
        )
        channel.overwrites_for = MagicMock(return_value=self._dual_scope_overwrite())
        records = [
            mute_repo.get_by_keys(100, 400, 50, MuteScope.CHAT_ONLY),
            mute_repo.get_by_keys(100, 400, 50, MuteScope.THREADS_ONLY),
        ]
        assert all(records)

        result = await service.unmute_records_batch(
            guild=guild,
            target=target,
            moderator=moderator,
            records=[r for r in records if r is not None],
        )

        assert len(result.succeeded) == 2
        assert not result.failed
        dm.send_unmute.assert_awaited_once()
        assert dm.send_unmute.await_args.kwargs["scope"] is MuteScope.CHAT_AND_THREADS
        mod_notifier.send_unmute_notice.assert_awaited_once()
        places = mod_notifier.send_unmute_notice.await_args.kwargs["places"]
        assert len(places) == 1

    async def test_two_channels_two_dms_one_mod_notice(
        self,
        service: ChannelMuteService,
        mute_repo: ChannelMuteRepository,
        dm: AsyncMock,
        mod_notifier: AsyncMock,
    ) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 100
        guild.name = "Test Guild"
        channel_a = make_text_channel(channel_id=400, name="alpha")
        channel_b = make_text_channel(channel_id=401, name="beta")
        channel_a.guild = guild
        channel_b.guild = guild
        deny = overwrite_with_deny()
        channel_a.overwrites_for = MagicMock(return_value=deny)
        channel_b.overwrites_for = MagicMock(return_value=deny)
        guild.get_channel = MagicMock(
            side_effect=lambda cid: channel_a if cid == 400 else channel_b
        )

        target = make_member(member_id=50)
        moderator = make_member(member_id=60)
        mute_repo.insert(sample_mute(mute_id=None, channel_id=400))
        mute_repo.insert(sample_mute(mute_id=None, channel_id=401))
        records = [
            mute_repo.get_by_keys(100, 400, 50, MuteScope.CHAT_ONLY),
            mute_repo.get_by_keys(100, 401, 50, MuteScope.CHAT_ONLY),
        ]

        result = await service.unmute_records_batch(
            guild=guild,
            target=target,
            moderator=moderator,
            records=[r for r in records if r is not None],
        )

        assert len(result.succeeded) == 2
        assert dm.send_unmute.await_count == 2
        mod_notifier.send_unmute_notice.assert_awaited_once()
        places = mod_notifier.send_unmute_notice.await_args.kwargs["places"]
        assert len(places) == 2


class TestForumMute:
    async def test_forum_mute_stores_applied_snapshot(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 100
        guild.name = "Test Guild"
        forum = make_forum_channel(channel_id=600, guild_id=100)
        forum.guild = guild
        forum.overwrites_for = MagicMock(return_value=overwrite_without_deny())
        guild.get_channel = MagicMock(return_value=forum)
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))

        async def partial_forum_apply(_ch: object, _mem: object, scope: MuteScope) -> list:
            assert scope is MuteScope.FORUM
            return [(SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS, SEND_MESSAGES_IN_THREADS_BIT)]

        overwrite_mgr.apply_mute = AsyncMock(side_effect=partial_forum_apply)

        saved, extended = await service.mute_channel(
            guild=guild,
            channel=forum,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=1),
            duration_text="1h",
            reason="forum",
            scope=MuteScope.FORUM,
        )

        assert extended is False
        assert saved.scope is MuteScope.FORUM
        assert saved.overwrite_snapshot is not None
        assert saved.overwrite_snapshot[SNAPSHOT_KEY_APPLIED] == [
            SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS
        ]

    async def test_extend_retries_forum_create(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 100
        guild.name = "Test Guild"
        forum = make_forum_channel(channel_id=600, guild_id=100)
        forum.guild = guild
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))
        existing = sample_mute(
            mute_id=None,
            channel_id=600,
            scope=MuteScope.FORUM,
            snapshot={
                SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS: None,
                SNAPSHOT_KEY_APPLIED: [SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS],
            },
        )
        inserted = mute_repo.insert(existing)

        async def add_create_on_extend(_ch: object, _mem: object, scope: MuteScope) -> list:
            return list(scope_bit_pairs(scope))

        overwrite_mgr.apply_mute = AsyncMock(side_effect=add_create_on_extend)

        updated, extended = await service.mute_channel(
            guild=guild,
            channel=forum,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=2),
            duration_text="2h",
            reason="extend",
            scope=MuteScope.FORUM,
        )

        assert extended is True
        assert updated.id == inserted.id
        overwrite_mgr.apply_mute.assert_awaited_once()
        refreshed = mute_repo.get_by_id(inserted.id)
        assert refreshed is not None
        assert SNAPSHOT_KEY_CREATE_PUBLIC_THREADS in (
            refreshed.overwrite_snapshot or {}
        ).get(SNAPSHOT_KEY_APPLIED, [])

    async def test_forum_unmute_reverts_only_applied_bits(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 100
        forum = make_forum_channel(channel_id=600, guild_id=100)
        forum.guild = guild
        forum.overwrites_for = MagicMock(
            return_value=discord.PermissionOverwrite.from_pair(
                discord.Permissions.none(),
                discord.Permissions(SEND_MESSAGES_IN_THREADS_BIT),
            )
        )
        guild.get_channel = MagicMock(return_value=forum)
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))
        mute_repo.insert(
            sample_mute(
                mute_id=None,
                channel_id=600,
                scope=MuteScope.FORUM,
                snapshot={
                    SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS: None,
                    SNAPSHOT_KEY_APPLIED: [SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS],
                },
            )
        )

        removed = await service.unmute_channel(
            guild=guild,
            channel=forum,
            target=target,
            moderator=mod,
            scope=MuteScope.FORUM,
        )

        assert removed is True
        overwrite_mgr.revert_mute.assert_awaited_once()
        pairs = overwrite_mgr.revert_mute.await_args.args[3]
        assert pairs == [
            (SNAPSHOT_KEY_SEND_MESSAGES_IN_THREADS, SEND_MESSAGES_IN_THREADS_BIT)
        ]


class TestKeyedLocks:
    async def test_same_key_runs_one_at_a_time(self) -> None:
        locks = KeyedLocks()
        key = (100, 400, 50, "chat_only")
        order: list[str] = []

        async def worker(name: str) -> None:
            async with locks.acquire(key):
                order.append(f"{name}:start")
                await asyncio.sleep(0.01)
                order.append(f"{name}:end")

        await asyncio.gather(worker("a"), worker("b"))

        assert order == ["a:start", "a:end", "b:start", "b:end"]

    async def test_different_keys_do_not_block(self) -> None:
        locks = KeyedLocks()
        order: list[str] = []

        async def worker(name: str, user_id: int) -> None:
            async with locks.acquire((100, 400, user_id, "chat_only")):
                order.append(f"{name}:start")
                await asyncio.sleep(0.01)
                order.append(f"{name}:end")

        await asyncio.gather(worker("a", 50), worker("b", 51))

        assert order == ["a:start", "b:start", "a:end", "b:end"]

    async def test_lock_dropped_after_use(self) -> None:
        locks = KeyedLocks()
        key = (100, 400, 50, "chat_only")

        async with locks.acquire(key):
            assert key in locks._locks

        assert locks._locks == {}
        assert locks._users == {}


class TestMuteChannelConcurrency:
    async def test_parallel_mutes_same_key_extend_instead_of_failing(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))

        async def slow_apply(*_a: object, **_k: object) -> list:
            await asyncio.sleep(0.01)
            return [(SNAPSHOT_KEY_SEND_MESSAGES, SEND_MESSAGES_BIT)]

        overwrite_mgr.apply_mute = AsyncMock(side_effect=slow_apply)

        results = await asyncio.gather(
            service.mute_channel(
                guild=guild,
                channel=channel,
                target=target,
                moderator=mod,
                duration_delta=timedelta(hours=1),
                duration_text="1h",
                reason="spam",
                scope=MuteScope.CHAT_ONLY,
            ),
            service.mute_channel(
                guild=guild,
                channel=channel,
                target=target,
                moderator=mod,
                duration_delta=timedelta(hours=2),
                duration_text="2h",
                reason="spam",
                scope=MuteScope.CHAT_ONLY,
            ),
        )

        assert sorted(extended for _, extended in results) == [False, True]
        assert len(mute_repo.list_for_user_in_channel(100, 400, 50)) == 1
        # The second command waited for the first, so it took the extend path
        # instead of re-reading permissions and applying the deny again.
        assert overwrite_mgr.apply_mute.await_count == 1
        overwrite_mgr.rollback_after_failed_db.assert_not_awaited()

    async def test_duplicate_insert_extends_and_keeps_deny(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        """Record appeared between the existence check and the insert."""
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))

        winner = mute_repo.insert(
            sample_mute(
                mute_id=None,
                guild_id=100,
                channel_id=400,
                user_id=50,
                scope=MuteScope.CHAT_ONLY,
            )
        )

        real_get_by_keys = mute_repo.get_by_keys
        seen: list[int] = []

        def racing_get_by_keys(*args: object, **kwargs: object) -> ChannelMute | None:
            seen.append(1)
            if len(seen) == 1:
                return None
            return real_get_by_keys(*args, **kwargs)  # type: ignore[arg-type]

        mute_repo.get_by_keys = racing_get_by_keys  # type: ignore[method-assign]

        saved, extended = await service.mute_channel(
            guild=guild,
            channel=channel,
            target=target,
            moderator=mod,
            duration_delta=timedelta(hours=5),
            duration_text="5h",
            reason="spam",
            scope=MuteScope.CHAT_ONLY,
        )

        assert extended is True
        assert saved.id == winner.id
        assert saved.expire_at > winner.expire_at
        mute_repo.get_by_keys = real_get_by_keys  # type: ignore[method-assign]
        assert len(mute_repo.list_for_user_in_channel(100, 400, 50)) == 1
        overwrite_mgr.rollback_after_failed_db.assert_not_awaited()

    async def test_duplicate_without_record_rolls_back(
        self,
        service: ChannelMuteService,
        overwrite_mgr: MagicMock,
        mute_repo: ChannelMuteRepository,
    ) -> None:
        guild, channel = _guild_and_channel()
        target = make_member(member_id=50)
        mod = make_member(member_id=60, role_ids=(10,))

        def duplicate_insert(_mute: ChannelMute) -> ChannelMute:
            raise DuplicateMuteError("duplicate")

        mute_repo.insert = duplicate_insert  # type: ignore[method-assign]

        with pytest.raises(DuplicateMuteError):
            await service.mute_channel(
                guild=guild,
                channel=channel,
                target=target,
                moderator=mod,
                duration_delta=timedelta(hours=1),
                duration_text="1h",
                reason=None,
                scope=MuteScope.CHAT_ONLY,
            )

        overwrite_mgr.rollback_after_failed_db.assert_awaited_once()
