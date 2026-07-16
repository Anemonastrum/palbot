from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine, TypeVar

import docker
from docker.errors import APIError, DockerException, NotFound
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("palworld-telegram-bot")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CONTAINER_NAME = os.getenv("PALWORLD_CONTAINER", "palworld-server").strip()
RESTART_WAIT_SECONDS = max(5, min(int(os.getenv("RESTART_WAIT_SECONDS", "10")), 300))
MAX_LOG_LINES = max(10, min(int(os.getenv("MAX_LOG_LINES", "100")), 500))


def parse_id_set(value: str) -> set[int]:
    result: set[int] = set()
    for item in re.split(r"[\s,]+", value.strip()):
        if not item:
            continue
        try:
            result.add(int(item))
        except ValueError as exc:
            raise RuntimeError(f"Invalid Telegram ID: {item!r}") from exc
    return result


ALLOWED_USER_IDS = parse_id_set(os.getenv("TELEGRAM_ALLOWED_USER_IDS", ""))
ALLOWED_CHAT_IDS = parse_id_set(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", ""))

if not BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN is required")
if not ALLOWED_USER_IDS:
    raise RuntimeError(
        "TELEGRAM_ALLOWED_USER_IDS is required. Use 0 temporarily, start the bot, "
        "send /id, then replace 0 with your real Telegram user ID."
    )

DOCKER = docker.from_env(timeout=300)
T = TypeVar("T")


async def in_thread(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    return await asyncio.to_thread(func, *args, **kwargs)


def get_container_sync() -> docker.models.containers.Container:
    return DOCKER.containers.get(CONTAINER_NAME)


async def get_container() -> docker.models.containers.Container:
    return await in_thread(get_container_sync)


def is_authorized(update: Update) -> bool:
    user = update.effective_user
    chat = update.effective_chat
    if user is None or chat is None:
        return False
    if user.id not in ALLOWED_USER_IDS:
        return False
    if ALLOWED_CHAT_IDS and chat.id not in ALLOWED_CHAT_IDS:
        return False
    return True


async def reject_unauthorized(update: Update) -> None:
    logger.warning(
        "Unauthorized access user=%s chat=%s",
        getattr(update.effective_user, "id", None),
        getattr(update.effective_chat, "id", None),
    )
    if update.callback_query:
        await update.callback_query.answer("Not authorized", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text(
            "Not authorized. Send /id and add your user ID to TELEGRAM_ALLOWED_USER_IDS."
        )


def authorized(
    handler: Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]],
) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]]:
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized(update):
            await reject_unauthorized(update)
            return
        await handler(update, context)

    return wrapper


async def send_typing(update: Update) -> None:
    if update.effective_chat:
        await update.effective_chat.send_action(ChatAction.TYPING)


async def reply_chunks(update: Update, text: str, *, code: bool = False) -> None:
    message = update.effective_message
    if message is None:
        return

    text = text.strip() or "Command completed successfully."
    max_len = 3900 if code else 4050
    chunks = [text[i : i + max_len] for i in range(0, len(text), max_len)]
    for chunk in chunks:
        if code:
            safe = chunk.replace("```", "` ` `")
            await message.reply_text(f"```\n{safe}\n```", parse_mode="Markdown")
        else:
            await message.reply_text(chunk)


def decode_exec_output(output: Any) -> str:
    if isinstance(output, tuple):
        stdout, stderr = output
        parts = [part for part in (stdout, stderr) if part]
        data = b"\n".join(parts)
    else:
        data = output or b""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace").strip()
    return str(data).strip()


def exec_in_container_sync(command: list[str]) -> str:
    container = get_container_sync()
    container.reload()
    if container.status != "running":
        raise RuntimeError(f"Container {CONTAINER_NAME!r} is not running")

    result = container.exec_run(command, demux=True)
    output = decode_exec_output(result.output)
    if result.exit_code != 0:
        raise RuntimeError(
            f"Command {' '.join(command)!r} failed with exit code {result.exit_code}: "
            f"{output or 'no output'}"
        )
    return output


async def exec_in_container(command: list[str]) -> str:
    return await in_thread(exec_in_container_sync, command)


def rest_call_sync(api: str, payload: dict[str, Any] | None = None) -> str:
    command = ["rest-cli", api]
    if payload is not None:
        command.append(json.dumps(payload, separators=(",", ":")))
    return exec_in_container_sync(command)


async def rest_call(api: str, payload: dict[str, Any] | None = None) -> str:
    return await in_thread(rest_call_sync, api, payload)


def extract_json(text: str) -> Any | None:
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char not in "[{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
            return value
        except json.JSONDecodeError:
            continue
    return None


def pretty_output(text: str) -> str:
    value = extract_json(text)
    if value is None:
        return text or "OK"
    return json.dumps(value, indent=2, ensure_ascii=False)


def human_bytes(value: float) -> str:
    if value < 0:
        return "n/a"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    if value == 0:
        return "0 B"
    index = min(int(math.log(value, 1024)), len(units) - 1)
    return f"{value / (1024**index):.1f} {units[index]}"


def human_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if not parts:
        parts.append(f"{seconds}s")
    return " ".join(parts)


def parse_started_at(value: str | None) -> datetime | None:
    if not value or value.startswith("0001-"):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def docker_stats_sync(container: docker.models.containers.Container) -> tuple[float, int, int]:
    stats = container.stats(stream=False)
    cpu_stats = stats.get("cpu_stats", {})
    precpu_stats = stats.get("precpu_stats", {})

    cpu_total = cpu_stats.get("cpu_usage", {}).get("total_usage", 0)
    precpu_total = precpu_stats.get("cpu_usage", {}).get("total_usage", 0)
    system_total = cpu_stats.get("system_cpu_usage", 0)
    presystem_total = precpu_stats.get("system_cpu_usage", 0)
    cpu_delta = cpu_total - precpu_total
    system_delta = system_total - presystem_total
    online_cpus = cpu_stats.get("online_cpus") or len(
        cpu_stats.get("cpu_usage", {}).get("percpu_usage", [])
    ) or 1
    cpu_percent = (
        (cpu_delta / system_delta) * online_cpus * 100
        if cpu_delta > 0 and system_delta > 0
        else 0.0
    )

    memory = stats.get("memory_stats", {})
    memory_usage = int(memory.get("usage", 0))
    memory_cache = int(memory.get("stats", {}).get("inactive_file", 0))
    memory_usage = max(0, memory_usage - memory_cache)
    memory_limit = int(memory.get("limit", 0))
    return cpu_percent, memory_usage, memory_limit


def container_status_sync(include_stats: bool = True) -> dict[str, Any]:
    container = get_container_sync()
    container.reload()
    state = container.attrs.get("State", {})
    status = state.get("Status", container.status)
    health = state.get("Health", {}).get("Status", "not configured")
    started_at = parse_started_at(state.get("StartedAt"))
    uptime = None
    if status == "running" and started_at:
        uptime = (datetime.now(timezone.utc) - started_at).total_seconds()

    result: dict[str, Any] = {
        "status": status,
        "health": health,
        "started_at": state.get("StartedAt"),
        "uptime": uptime,
        "restart_policy": container.attrs.get("HostConfig", {})
        .get("RestartPolicy", {})
        .get("Name", "no"),
    }
    if include_stats and status == "running":
        cpu, memory_usage, memory_limit = docker_stats_sync(container)
        result.update(
            {
                "cpu": cpu,
                "memory_usage": memory_usage,
                "memory_limit": memory_limit,
            }
        )
    return result


async def container_status(include_stats: bool = True) -> dict[str, Any]:
    return await in_thread(container_status_sync, include_stats)


def format_players(text: str) -> str:
    data = extract_json(text)
    if not isinstance(data, dict) or not isinstance(data.get("players"), list):
        return pretty_output(text)

    players = data["players"]
    if not players:
        return "Online players: 0"

    lines = [f"Online players: {len(players)}"]
    for index, player in enumerate(players, start=1):
        if not isinstance(player, dict):
            lines.append(f"{index}. {player}")
            continue
        name = player.get("name") or player.get("accountName") or "Unknown"
        account = player.get("accountName")
        user_id = player.get("userId") or "unknown"
        level = player.get("level", "?")
        ping = player.get("ping", "?")
        account_part = f" / {account}" if account and account != name else ""
        lines.append(
            f"{index}. {name}{account_part}\n"
            f"   ID: {user_id}\n"
            f"   Level: {level} | Ping: {ping} ms"
        )
    return "\n".join(lines)


async def safe_command(update: Update, operation: Callable[[], Coroutine[Any, Any, str]]) -> None:
    try:
        await send_typing(update)
        output = await operation()
        await reply_chunks(update, output)
    except NotFound:
        await reply_chunks(update, f"Docker container {CONTAINER_NAME!r} was not found.")
    except (APIError, DockerException, RuntimeError, ValueError) as exc:
        logger.exception("Command failed")
        await reply_chunks(update, f"Command failed: {exc}")


async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context
    user = update.effective_user
    chat = update.effective_chat
    if update.effective_message and user and chat:
        await update.effective_message.reply_text(
            f"Telegram user ID: {user.id}\nTelegram chat ID: {chat.id}"
        )


@authorized
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context
    await update.effective_message.reply_text(
        "Palworld server manager is ready.\n\n"
        "Use /status for container health or /help for all commands."
    )


@authorized
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context
    await update.effective_message.reply_text(
        "Palworld commands\n"
        "/status - container state, CPU, RAM, uptime and player count\n"
        "/players - list online players\n"
        "/info - Palworld server information\n"
        "/metrics - Palworld REST metrics\n"
        "/save - save the world\n"
        "/backup - save and create a backup\n"
        "/announce <message> - broadcast to players\n"
        "/kick <userId> [message] - kick a player\n"
        "/ban <userId> [message] - ban a player\n"
        "/unban <userId> - unban a player\n"
        "/logs [lines] - recent container logs\n"
        "/startserver - start the Docker container\n"
        "/stopserver - stop after confirmation\n"
        "/restart - graceful restart after confirmation\n"
        "/id - show your Telegram user and chat IDs"
    )


@authorized
async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context

    async def operation() -> str:
        status = await container_status(include_stats=True)
        lines = [
            f"Container: {CONTAINER_NAME}",
            f"State: {status['status']}",
            f"Health: {status['health']}",
            f"Restart policy: {status['restart_policy']}",
        ]
        if status.get("uptime") is not None:
            lines.append(f"Uptime: {human_duration(status['uptime'])}")
        if "cpu" in status:
            lines.append(f"CPU: {status['cpu']:.1f}%")
            memory_limit = status.get("memory_limit", 0)
            memory_text = human_bytes(status.get("memory_usage", 0))
            if memory_limit:
                memory_text += f" / {human_bytes(memory_limit)}"
            lines.append(f"Memory: {memory_text}")

        if status["status"] == "running":
            try:
                players_text = await rest_call("players")
                players_data = extract_json(players_text)
                players = players_data.get("players", []) if isinstance(players_data, dict) else []
                lines.append(f"Online players: {len(players)}")
            except Exception as exc:  # Status remains useful even if Palworld is booting.
                lines.append(f"Palworld API: unavailable ({exc})")
        return "\n".join(lines)

    await safe_command(update, operation)


@authorized
async def players_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context
    await safe_command(update, lambda: players_operation())


async def players_operation() -> str:
    return format_players(await rest_call("players"))


@authorized
async def info_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context
    await safe_command(update, lambda: pretty_rest_operation("info"))


@authorized
async def metrics_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context
    await safe_command(update, lambda: pretty_rest_operation("metrics"))


async def pretty_rest_operation(api: str) -> str:
    return pretty_output(await rest_call(api))


@authorized
async def save_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context

    async def operation() -> str:
        output = await rest_call("save")
        return f"World save completed.\n{pretty_output(output)}" if output else "World save completed."

    await safe_command(update, operation)


@authorized
async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    async def operation() -> str:
        lock: asyncio.Lock = context.application.bot_data["operation_lock"]
        async with lock:
            await rest_call("save")
            output = await exec_in_container(["backup"])
        return f"Backup completed.\n{output}" if output else "Backup completed in /palworld/backups/."

    await safe_command(update, operation)


@authorized
async def announce_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = " ".join(context.args).strip()
    if not message:
        await update.effective_message.reply_text("Usage: /announce <message>")
        return
    if len(message) > 500:
        await update.effective_message.reply_text("Announcement is limited to 500 characters.")
        return

    async def operation() -> str:
        output = await rest_call("announce", {"message": message})
        return f"Announcement sent.\n{pretty_output(output)}" if output else "Announcement sent."

    await safe_command(update, operation)


async def moderation_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    action: str,
) -> None:
    if not context.args:
        await update.effective_message.reply_text(
            f"Usage: /{action} <userId>" + (" [message]" if action in {"kick", "ban"} else "")
        )
        return

    user_id = context.args[0].strip()
    if len(user_id) > 128 or not re.fullmatch(r"[A-Za-z0-9_:\-]+", user_id):
        await update.effective_message.reply_text("Invalid Palworld user ID.")
        return

    payload: dict[str, Any] = {"userid": user_id}
    if action in {"kick", "ban"}:
        message = " ".join(context.args[1:]).strip()
        if message:
            payload["message"] = message[:500]

    async def operation() -> str:
        output = await rest_call(action, payload)
        return f"{action.capitalize()} completed.\n{pretty_output(output)}" if output else f"{action.capitalize()} completed."

    await safe_command(update, operation)


@authorized
async def kick_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await moderation_command(update, context, "kick")


@authorized
async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await moderation_command(update, context, "ban")


@authorized
async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await moderation_command(update, context, "unban")


@authorized
async def logs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = MAX_LOG_LINES
    if context.args:
        try:
            lines = max(10, min(int(context.args[0]), MAX_LOG_LINES))
        except ValueError:
            await update.effective_message.reply_text("Usage: /logs [number of lines]")
            return

    async def operation() -> str:
        container = await get_container()
        data = await in_thread(
            container.logs,
            tail=lines,
            timestamps=True,
            stdout=True,
            stderr=True,
        )
        output = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
        return output or "No logs available."

    try:
        await send_typing(update)
        output = await operation()
        await reply_chunks(update, output, code=True)
    except (APIError, DockerException, NotFound, RuntimeError) as exc:
        logger.exception("Logs command failed")
        await reply_chunks(update, f"Command failed: {exc}")


@authorized
async def start_server_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    async def operation() -> str:
        lock: asyncio.Lock = context.application.bot_data["operation_lock"]
        async with lock:
            container = await get_container()
            await in_thread(container.reload)
            if container.status == "running":
                return "Palworld container is already running."
            await in_thread(container.start)
            await asyncio.sleep(3)
            await in_thread(container.reload)
            return f"Palworld container state: {container.status}."

    await safe_command(update, operation)


def confirmation_keyboard(action: str, user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"Confirm {action}", callback_data=f"server:{action}:{user_id}"
                ),
                InlineKeyboardButton("Cancel", callback_data=f"server:cancel:{user_id}"),
            ]
        ]
    )


@authorized
async def stop_server_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context
    user_id = update.effective_user.id
    await update.effective_message.reply_text(
        "Stop the Palworld server? A world save will be attempted first.",
        reply_markup=confirmation_keyboard("stop", user_id),
    )


@authorized
async def restart_server_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context
    user_id = update.effective_user.id
    await update.effective_message.reply_text(
        f"Restart the Palworld server with a {RESTART_WAIT_SECONDS}-second warning?",
        reply_markup=confirmation_keyboard("restart", user_id),
    )


def stop_server_sync() -> str:
    container = get_container_sync()
    container.reload()
    if container.status != "running":
        return f"Palworld container is already {container.status}."

    save_error = ""
    try:
        rest_call_sync("save")
    except Exception as exc:
        save_error = f" World save warning: {exc}"

    container.stop(timeout=60)
    container.reload()
    return f"Palworld container state: {container.status}.{save_error}"


async def graceful_restart() -> str:
    container = await get_container()
    await in_thread(container.reload)
    if container.status != "running":
        await in_thread(container.start)
        return "Palworld container was stopped and has been started."

    old_started_at = container.attrs.get("State", {}).get("StartedAt")
    await rest_call("save")
    await rest_call(
        "shutdown",
        {
            "waittime": RESTART_WAIT_SECONDS,
            "message": f"Server restarting in {RESTART_WAIT_SECONDS} seconds.",
        },
    )

    await asyncio.sleep(RESTART_WAIT_SECONDS + 12)
    await in_thread(container.reload)
    new_started_at = container.attrs.get("State", {}).get("StartedAt")

    if container.status != "running":
        await in_thread(container.start)
        await asyncio.sleep(3)
        await in_thread(container.reload)
        return f"Restart completed; container state: {container.status}."

    if new_started_at == old_started_at:
        logger.warning("Graceful shutdown did not restart container; using Docker restart fallback")
        await in_thread(container.restart, timeout=60)
        await asyncio.sleep(3)
        await in_thread(container.reload)
        return f"Restart completed using Docker fallback; state: {container.status}."

    return f"Graceful restart completed; container state: {container.status}."


async def server_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.from_user is None:
        return
    if not is_authorized(update):
        await reject_unauthorized(update)
        return

    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[0] != "server":
        await query.answer("Invalid action", show_alert=True)
        return

    _, action, requester_text = parts
    try:
        requester = int(requester_text)
    except ValueError:
        await query.edit_message_text("Invalid action owner.")
        return

    if query.from_user.id != requester:
        await query.answer("Only the person who requested this action may confirm it.", show_alert=True)
        return

    await query.answer()

    if action == "cancel":
        await query.edit_message_text("Action cancelled.")
        return

    lock: asyncio.Lock = context.application.bot_data["operation_lock"]
    try:
        await query.edit_message_text(f"Executing {action}...")
        async with lock:
            if action == "stop":
                result = await in_thread(stop_server_sync)
            elif action == "restart":
                result = await graceful_restart()
            else:
                result = "Unknown action."
        await query.edit_message_text(result)
    except (APIError, DockerException, NotFound, RuntimeError, ValueError) as exc:
        logger.exception("Server action failed")
        await query.edit_message_text(f"Action failed: {exc}")


async def post_init(application: Application) -> None:
    application.bot_data["operation_lock"] = asyncio.Lock()
    await application.bot.set_my_commands(
        [
            BotCommand("status", "Server and container status"),
            BotCommand("players", "List online players"),
            BotCommand("save", "Save the world"),
            BotCommand("backup", "Save and create backup"),
            BotCommand("announce", "Broadcast a message"),
            BotCommand("logs", "Show recent logs"),
            BotCommand("startserver", "Start the container"),
            BotCommand("stopserver", "Stop the container"),
            BotCommand("restart", "Gracefully restart server"),
            BotCommand("help", "Show all commands"),
            BotCommand("id", "Show Telegram IDs"),
        ]
    )
    try:
        await in_thread(DOCKER.ping)
        logger.info("Connected to Docker; managing container %s", CONTAINER_NAME)
    except DockerException:
        logger.exception("Cannot connect to Docker socket")
        raise


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception while processing update %r", update, exc_info=context.error)


def main() -> None:
    application = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    application.add_handler(CommandHandler("id", id_command))
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("players", players_command))
    application.add_handler(CommandHandler("info", info_command))
    application.add_handler(CommandHandler("metrics", metrics_command))
    application.add_handler(CommandHandler("save", save_command))
    application.add_handler(CommandHandler("backup", backup_command))
    application.add_handler(CommandHandler("announce", announce_command))
    application.add_handler(CommandHandler("kick", kick_command))
    application.add_handler(CommandHandler("ban", ban_command))
    application.add_handler(CommandHandler("unban", unban_command))
    application.add_handler(CommandHandler("logs", logs_command))
    application.add_handler(CommandHandler("startserver", start_server_command))
    application.add_handler(CommandHandler("stopserver", stop_server_command))
    application.add_handler(CommandHandler("restart", restart_server_command))
    application.add_handler(CallbackQueryHandler(server_callback, pattern=r"^server:"))
    application.add_error_handler(error_handler)
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
