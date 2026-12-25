# Docker deployment

Cerebro runs PostgreSQL as a managed Compose service. Database files are persisted in the named `postgres_data` volume, and Cerebro waits for PostgreSQL's health check before starting.

1. Copy `.env.example` to `.env`.
2. Set `OBSIDIAN_VAULT_PATH` to the absolute host path of the vault.
3. Set the PostgreSQL credentials, `TELEGRAM_BOT_TOKEN`, and `GEMINI_API_KEY` if voice answers are required.
4. Ensure Ollama is reachable at `OLLAMA_BASE_URL` and has the configured chat and embedding models.
5. Start Cerebro with `docker compose up --build -d`.

Compose builds one `cerebro:latest` image and runs it alongside a `postgres:16-alpine` container. The Cerebro container starts only after PostgreSQL is healthy, then starts the API and Telegram polling. The API initializes the schema, indexes existing notes, and watches `/vault` for Markdown changes. PostgreSQL is reached internally at `postgres:5432`; Ollama remains external and is reached through `host.docker.internal` by default.

Useful commands:

```sh
docker compose ps
docker compose logs -f cerebro
curl http://localhost:8000/health
curl 'http://localhost:8000/search?q=your%20topic'
docker compose down
```

`docker compose down` preserves the database volume. To remove the stored PostgreSQL data as well, explicitly run `docker compose down -v`.

The vault is mounted read-only. PostgreSQL stores note metadata, section content and vectors, generated questions, Telegram users, answers, session overviews, and review history. See [README.md](README.md) for the schema and review behavior.
