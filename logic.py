from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import discord
import pytz
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from config import (
    CALENDARS,
    DAYS_AHEAD,
    ENABLE_STATUS_UPDATE,
    EVENT_GRACE_TIME,
    EVENT_MAPPING_FILE,
    EVENT_SHORT_TITLES,
    FALLBACK_VOICE_CHANNEL_ID,
    IMAGE_DIRECTORY,
    SCOPES,
    SERVER_TZ,
    SERVICE_ACCOUNT_FILE,
    STATUS_MESSAGE_FORMAT,
    GUILD_ID,
)


_guild: discord.Guild | None = None
_event_mappings: dict[str, dict[str, str]] = {}
_sync_lock = asyncio.Lock()
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


async def store_server_info(bot: discord.Client) -> bool:
    """Cache the configured guild for subsequent event and image operations."""
    global _guild

    guild = bot.get_guild(GUILD_ID)
    if guild is None:
        _guild = None
        return False

    _guild = guild
    return True


def load_event_mappings() -> None:
    """Load Google Calendar event IDs mapped to Discord scheduled-event IDs."""
    global _event_mappings

    mapping_path = Path(EVENT_MAPPING_FILE)
    if not mapping_path.exists():
        _event_mappings = {}
        _save_event_mappings()
        return

    try:
        saved = json.loads(mapping_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Unable to read event mappings from {mapping_path}: {exc}") from exc

    if not isinstance(saved, dict):
        raise RuntimeError(f"Event mappings in {mapping_path} must be a JSON object.")

    mappings: dict[str, dict[str, str]] = {}
    for key, value in saved.items():
        if isinstance(value, str):
            mappings[key] = {"discord_event_id": value, "calendar_id": ""}
        elif (
            isinstance(value, dict)
            and isinstance(value.get("discord_event_id"), str)
        ):
            mappings[key] = {
                "discord_event_id": value["discord_event_id"],
                "calendar_id": str(value.get("calendar_id", "")),
            }
    _event_mappings = mappings


def _save_event_mappings() -> None:
    mapping_path = Path(EVENT_MAPPING_FILE)
    mapping_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = mapping_path.with_name(mapping_path.name + ".tmp")
    temporary_path.write_text(
        json.dumps(_event_mappings, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary_path, mapping_path)


def _event_key(calendar_id: str, event_id: str) -> str:
    return f"{calendar_id}:{event_id}"


def _fetch_google_events(
    start: datetime, end: datetime
) -> tuple[list[tuple[str, dict[str, Any]]], list[str]]:
    credentials = Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE, scopes=SCOPES
    )
    service = build("calendar", "v3", credentials=credentials, cache_discovery=False)
    events: list[tuple[str, dict[str, Any]]] = []
    errors: list[str] = []

    for calendar_id in CALENDARS:
        page_token = None
        try:
            while True:
                response = (
                    service.events()
                    .list(
                        calendarId=calendar_id,
                        timeMin=start.isoformat(),
                        timeMax=end.isoformat(),
                        singleEvents=True,
                        orderBy="startTime",
                        showDeleted=True,
                        pageToken=page_token,
                    )
                    .execute()
                )
                events.extend(
                    (calendar_id, item) for item in response.get("items", [])
                )
                page_token = response.get("nextPageToken")
                if page_token is None:
                    break
        except HttpError as exc:
            errors.append(
                f"Could not fetch calendar {calendar_id}: HTTP {exc.resp.status}."
            )

    return events, errors


def _parse_event_time(event_part: dict[str, Any]) -> datetime | None:
    value = event_part.get("dateTime")
    if not value:
        return None

    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        time_zone = event_part.get("timeZone")
        parsed = parsed.replace(
            tzinfo=ZoneInfo(time_zone) if time_zone else timezone.utc
        )
    return parsed


def _voice_channel_for_event(location: str | None) -> discord.VoiceChannel | discord.StageChannel | None:
    if _guild is None:
        raise RuntimeError("The configured Discord server has not been loaded.")

    if location:
        for channel in _guild.channels:
            if (
                isinstance(channel, (discord.VoiceChannel, discord.StageChannel))
                and channel.name.casefold() == location.strip().casefold()
            ):
                return channel

    if FALLBACK_VOICE_CHANNEL_ID is not None:
        fallback = _guild.get_channel(FALLBACK_VOICE_CHANNEL_ID)
        if not isinstance(fallback, (discord.VoiceChannel, discord.StageChannel)):
            raise ValueError(
                f"Fallback channel {FALLBACK_VOICE_CHANNEL_ID} is missing or is not a voice channel."
            )
        return fallback

    return None


def _event_image(title: str) -> bytes | None:
    image_directory = Path(IMAGE_DIRECTORY)
    if not image_directory.is_dir():
        return None

    for extension in _IMAGE_EXTENSIONS:
        image_path = image_directory / f"{title}{extension}"
        if image_path.parent.resolve() == image_directory.resolve() and image_path.is_file():
            return image_path.read_bytes()
    return None


def _event_description(item: dict[str, Any]) -> str:
    return str(item.get("description", ""))[:1000]


def _event_title(item: dict[str, Any]) -> str:
    return str(item.get("summary") or "Untitled event")[:100]


def _scheduled_event_kwargs(
    item: dict[str, Any],
    start: datetime,
    end: datetime,
    image: bytes | None,
) -> dict[str, Any]:
    location = item.get("location")
    voice_channel = _voice_channel_for_event(location)
    kwargs: dict[str, Any] = {
        "name": _event_title(item),
        "description": _event_description(item),
        "start_time": start,
        "end_time": end,
        "privacy_level": discord.PrivacyLevel.guild_only,
    }

    if voice_channel is not None:
        kwargs.update(
            entity_type=discord.EntityType.voice,
            channel=voice_channel,
        )
    else:
        kwargs.update(
            entity_type=discord.EntityType.external,
            location=str(location or "Online")[:100],
        )

    if image is not None:
        kwargs["image"] = image
    return kwargs


def _status_text(item: dict[str, Any], start: datetime) -> str:
    server_timezone = pytz.timezone(SERVER_TZ)
    local_start = start.astimezone(server_timezone)
    event_name = _event_title(item)
    for title, short_title in EVENT_SHORT_TITLES.items():
        if event_name.casefold() == title.casefold():
            event_name = short_title
            break

    now = datetime.now(timezone.utc).astimezone(server_timezone)
    next_text = (
        local_start.strftime("%A")
        if local_start - now < timedelta(days=7)
        else f"{local_start.strftime('%B')} {local_start.day}"
    )
    event_marker = "__DRVG_EVENT_PLACEHOLDER__"
    next_marker = "__DRVG_NEXT_PLACEHOLDER__"
    formatted = (
        STATUS_MESSAGE_FORMAT.replace("%event", event_marker)
        .replace("%next", next_marker)
    )
    return local_start.strftime(formatted).replace(event_marker, event_name).replace(
        next_marker, next_text
    )[:128]


async def _update_status(bot: discord.Client, events: list[tuple[str, dict[str, Any]]]) -> None:
    if not ENABLE_STATUS_UPDATE or not events:
        return

    upcoming: list[tuple[datetime, dict[str, Any]]] = []
    for _, item in events:
        start = _parse_event_time(item.get("start", {}))
        if start is not None and item.get("status") != "cancelled":
            upcoming.append((start, item))
    if not upcoming:
        return

    start, item = min(upcoming, key=lambda event: event[0])
    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name=_status_text(item, start),
        )
    )


async def fetch_and_create_events(bot: discord.Client) -> list[str]:
    """Fetch upcoming Google events and create or update their Discord events."""
    if _guild is None or _guild.id != GUILD_ID:
        if not await store_server_info(bot):
            return [f"Discord server {GUILD_ID} is not available to the bot."]

    async with _sync_lock:
        now = datetime.now(timezone.utc)
        calendar_events, messages = await asyncio.to_thread(
            _fetch_google_events,
            now,
            now + timedelta(days=DAYS_AHEAD),
        )
        await _update_status(bot, calendar_events)

        try:
            scheduled_events = await _guild.fetch_scheduled_events()
        except discord.HTTPException as exc:
            return messages + [f"Could not fetch Discord events: {exc}"]
        scheduled_by_id = {str(event.id): event for event in scheduled_events}
        changed_mappings = False
        grace_cutoff = now + timedelta(minutes=EVENT_GRACE_TIME)

        for calendar_id, item in calendar_events:
            google_id = item.get("id")
            if not google_id:
                continue
            key = _event_key(calendar_id, google_id)
            mapping = _event_mappings.get(key)
            discord_id = mapping.get("discord_event_id") if mapping else None
            scheduled = scheduled_by_id.get(discord_id) if discord_id else None

            if item.get("status") == "cancelled":
                if scheduled is not None:
                    try:
                        await scheduled.delete()
                        messages.append(f"Cancelled Discord event: {scheduled.name}")
                    except discord.NotFound:
                        messages.append(
                            f"Discord event for cancelled Google event {google_id} was already gone."
                        )
                    except discord.HTTPException as exc:
                        messages.append(
                            f"Could not cancel Discord event for Google event {google_id}: {exc}"
                        )
                        continue
                if key in _event_mappings:
                    del _event_mappings[key]
                    changed_mappings = True
                continue

            start = _parse_event_time(item.get("start", {}))
            end = _parse_event_time(item.get("end", {}))
            if start is None or end is None:
                continue
            if start <= grace_cutoff:
                continue

            try:
                kwargs = _scheduled_event_kwargs(
                    item,
                    start,
                    end,
                    _event_image(_event_title(item)),
                )
                if scheduled is None:
                    scheduled = await _guild.create_scheduled_event(**kwargs)
                    messages.append(f"Created Discord event: {scheduled.name}")
                else:
                    await scheduled.edit(**kwargs)
                    messages.append(f"Updated Discord event: {scheduled.name}")
                _event_mappings[key] = {
                    "calendar_id": calendar_id,
                    "discord_event_id": str(scheduled.id),
                }
                changed_mappings = True
            except (discord.HTTPException, OSError, ValueError) as exc:
                messages.append(
                    f"Could not sync Google event {google_id}: {exc}"
                )

        if changed_mappings:
            _save_event_mappings()
        if not messages:
            messages.append("No Discord events needed updating.")
        return messages


async def update_existing_event_images() -> list[str]:
    """Apply matching image files to the server's existing scheduled events."""
    if _guild is None:
        return ["The configured Discord server has not been loaded."]

    try:
        scheduled_events = await _guild.fetch_scheduled_events()
    except discord.HTTPException as exc:
        return [f"Could not fetch Discord events: {exc}"]

    messages: list[str] = []
    for event in scheduled_events:
        try:
            image = _event_image(event.name)
            if image is None:
                continue
            await event.edit(image=image)
            messages.append(f"Updated image for: {event.name}")
        except (discord.HTTPException, OSError) as exc:
            messages.append(f"Could not update image for {event.name}: {exc}")

    if not messages:
        messages.append("No matching event images were found.")
    return messages
