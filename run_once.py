import asyncio
import json
from pathlib import Path

import discord

from config import CALENDARS, GUILD_ID, SERVICE_ACCOUNT_FILE, TOKEN
from logic import fetch_and_create_events, load_event_mappings, store_server_info


async def run_sync() -> None:
    client = discord.Client(intents=discord.Intents.default())
    start_task = asyncio.create_task(client.start(TOKEN))
    ready_task = asyncio.create_task(
        asyncio.wait_for(client.wait_until_ready(), timeout=120)
    )

    try:
        done, _ = await asyncio.wait(
            (start_task, ready_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if start_task in done:
            await start_task
            raise RuntimeError("Discord disconnected before the bot became ready.")
        await ready_task

        if not await store_server_info(client):
            raise RuntimeError(
                f"Discord server {GUILD_ID} is not available to the bot."
            )

        load_event_mappings()
        for message in await fetch_and_create_events(client):
            print(message)
    finally:
        ready_task.cancel()
        await client.close()
        if not start_task.done():
            await start_task


def main() -> None:
    if TOKEN == "YOUR_DISCORD_BOT_TOKEN":
        raise SystemExit("Set the DISCORD_TOKEN Actions secret.")
    if GUILD_ID == 123456789012345678:
        raise SystemExit("Set the DISCORD_GUILD_ID Actions variable.")
    if not CALENDARS or any("dummy_calendar_id" in item for item in CALENDARS):
        raise SystemExit("Set GOOGLE_CALENDAR_IDS in Actions variables.")

    service_account_path = Path(SERVICE_ACCOUNT_FILE)
    try:
        service_account = json.loads(service_account_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(
            f"Could not read the Google service-account JSON file: {exc}"
        ) from exc
    if not isinstance(service_account, dict) or not service_account.get("client_email"):
        raise SystemExit("The Google service-account JSON file is invalid.")

    asyncio.run(run_sync())


if __name__ == "__main__":
    main()
