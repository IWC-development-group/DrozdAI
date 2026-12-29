# DrozdAI

View DrozdAI API specification [here](drozdai_api.md)

## Telegram bot

Run:

```bat
run_bot.bat
```

### Configuration (`config.env`)

The bot reads settings from `config.env`:

- `TOKEN`, `API_ID`, `API_HASH` - Telegram bot credentials.
- `PROXY_HOST`, `PROXY_PORT`, `PROXY_SECRET` - optional MTProto proxy settings.
- `MODEL_SERVERS` - comma-separated list of DrozdAI model server base URLs.

Example:

```env
MODEL_SERVERS=http://localhost:5001,http://192.168.1.10:5001
```

How model discovery works:

- The bot treats `MODEL_SERVERS` as the list of available model servers.
- For each server it calls `GET /about` (DrozdAI API) to read `model_name` and `model_description`.
- In Telegram, users see only model names (no server addresses). The `/model` command opens an inline button menu for selecting a model.
- Temperature and answer length are stored separately for each chat.
- Prompts to the same model server are queued (`В очереди...` -> `Думаю...`) and sent one by one; different servers process requests in parallel.
- If a server still replies `MODEL_IS_BUSY` (e.g. occupied by an external client), the bot automatically waits `retry_after` seconds and retries the same prompt without asking the user to resend it.