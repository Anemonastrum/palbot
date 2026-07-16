# Palworld Telegram Bot

Telegram management bot for `thijsvanloef/palworld-server-docker`, designed to run as a second Docker container inside the same Proxmox LXC.

## Features

- Docker status, CPU, memory, uptime, health and logs
- Palworld server info, metrics and online player list
- Save and backup
- In-game announcements
- Kick, ban and unban using the Palworld REST API user ID
- Start, confirmed stop and confirmed graceful restart
- Telegram user-ID and optional chat-ID allowlists

## 1. Verify the existing Palworld container

The default expected container name is `palworld-server`:

```bash
docker ps -a --filter name=palworld-server
docker exec palworld-server rest-cli info
docker exec palworld-server rest-cli players
```

In the Palworld `.env` or Compose environment, ensure these values exist:

```env
ADMIN_PASSWORD=replace_with_a_strong_password
REST_API_ENABLED=True
REST_API_PORT=8212
```

Do not port-forward TCP 8212. The bot executes `rest-cli` inside the Palworld container, so the API does not need to be publicly exposed.

Your Palworld Compose service should also retain:

```yaml
container_name: palworld-server
restart: unless-stopped
stop_grace_period: 60s
```

## 2. Create the Telegram bot

1. Open a Telegram chat with `@BotFather`.
2. Send `/newbot` and follow the prompts.
3. Copy the bot token. Keep it private.

## 3. Configure and launch

```bash
cd palworld-telegram-bot
./install.sh
nano .env
```

Set at least:

```env
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_ALLOWED_USER_IDS=0
PALWORLD_CONTAINER=palworld-server
```

Start the bot:

```bash
docker compose up -d --build
docker compose logs -f
```

Open your new bot in Telegram and send:

```text
/id
```

Replace `TELEGRAM_ALLOWED_USER_IDS=0` with the returned user ID, then recreate the bot:

```bash
nano .env
docker compose up -d --force-recreate
```

For more than one administrator:

```env
TELEGRAM_ALLOWED_USER_IDS=123456789,987654321
```

To restrict the bot to one group or private chat, also set:

```env
TELEGRAM_ALLOWED_CHAT_IDS=-1001234567890
```

## Commands

```text
/status
/players
/info
/metrics
/save
/backup
/announce Server maintenance in 10 minutes
/kick steam_00000000000000000 Optional reason
/ban steam_00000000000000000 Optional reason
/unban steam_00000000000000000
/logs 100
/startserver
/stopserver
/restart
/id
/help
```

`/stopserver` and `/restart` use confirmation buttons. A restart saves the world, requests a Palworld REST shutdown with a warning, and checks that Docker brought the container back. It uses Docker restart as a fallback.

## Proxmox LXC notes

Docker must already work inside the LXC. A typical Proxmox host setting is:

```bash
pct set <CTID> -features nesting=1,keyctl=1
```

Restart the LXC after changing its features. This bot itself does not require FUSE. FUSE is only relevant when your nested Docker installation needs `fuse-overlayfs` as its storage driver.

The mounted `/var/run/docker.sock` belongs to the Docker daemon inside the LXC, not the Proxmox host. Access to this socket is effectively administrator-level access to every Docker container in that LXC. The Telegram allowlist is therefore mandatory; never expose the bot token or add unknown users.

## Troubleshooting

### Permission denied on `/var/run/docker.sock`

```bash
stat -c '%g %A %n' /var/run/docker.sock
./install.sh
docker compose up -d --force-recreate
```

### Container not found

```bash
docker ps -a --format '{{.Names}}'
```

Set the exact name in `.env`:

```env
PALWORLD_CONTAINER=your_actual_container_name
```

### `rest-cli` connection failed

The game may still be booting, or REST API configuration is incorrect:

```bash
docker exec palworld-server rest-cli info
docker logs --tail 200 palworld-server
```

Verify `REST_API_ENABLED=True` and a non-empty `ADMIN_PASSWORD`, then recreate the Palworld container.

### `/logs` returns nothing

Docker log retrieval normally requires the `json-file` or `journald` logging driver. Check:

```bash
docker inspect palworld-server --format '{{.HostConfig.LogConfig.Type}}'
```
