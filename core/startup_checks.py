"""Startup permission and configuration checks logged to the console."""

from __future__ import annotations

import logging

import discord

from core.config_loader import AppConfig

logger = logging.getLogger("ellie_bot")


def collect_guild_mute_permission_issues(member: discord.Member) -> list[str]:
    """Guild-level permissions required by the channel mutes module."""
    missing: list[str] = []
    perms = member.guild_permissions

    if not perms.manage_channels:
        missing.append("право сервера «Управление каналами»")
    if not perms.manage_roles:
        missing.append("право сервера «Управление ролями»")

    return missing


async def run_startup_checks(
    guild: discord.Guild,
    app_config: AppConfig,
) -> None:
    """
    Verify bot permissions for enabled modules and log issues to the console.

    Missing permissions do not stop the bot; they are reported so operators
    can fix configuration before features fail at runtime.
    """
    me = guild.me
    if me is None:
        logger.error("Startup checks skipped: guild.me is unavailable")
        return

    issues: list[str] = []

    for item in collect_guild_mute_permission_issues(me):
        issues.append(f"[channel_mutes] {item}")

    if not issues:
        logger.info("Startup permission checks passed")
        return

    logger.warning(
        "Startup permission checks found %s issue(s):\n%s",
        len(issues),
        "\n".join(f"  • {item}" for item in issues),
    )
