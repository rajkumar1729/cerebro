# Cerebro

Cerebro indexes an Obsidian Markdown vault into PostgreSQL, embeds each section through Ollama, and runs adaptive active-recall reviews in Telegram.

## Architecture

- The FastAPI service initializes the PostgreSQL schema, reconciles existing vault notes, and watches the mounted vault for changes.
- Notes are split by Markdown heading hierarchy. Sections, source paths, review state, and embedding arrays are stored in PostgreSQL. Semantic search ranks stored section embeddings by cosine similarity.
- The Telegram service loads due sections, generates and persists MCQ, MSQ, and short-answer questions, evaluates answers, and records session summaries and feedback.
- Weak sessions are scheduled for the next day. Satisfied sessions advance the section through the configured 1, 3, 7, 14, 30, 60, and 120 day stages.
- Voice answers are downloaded from Telegram as OGG bytes and sent directly to Gemini multimodal input. Configure `GEMINI_API_KEY` to enable voice evaluation.

## Run with Docker Compose

Compose starts PostgreSQL alongside Cerebro and persists it in the `postgres_data` named volume. Create `.env` from `.env.example`, set the vault path, database credentials, Telegram token, and LLM settings, then start the services:

```sh
cp .env.example .env
# Edit .env before starting
docker compose up --build -d
```

Compose builds the `cerebro:latest` image and runs it with a `postgres:16-alpine` database container. PostgreSQL is initialized before Cerebro starts, and its data persists in the `postgres_data` volume. Inside the Cerebro container, the API starts first and the Telegram bot starts after the API is healthy. The API listens on `http://localhost:8000`; its health endpoint is `/health` and API docs are at `/docs`. The Telegram bot uses long polling and needs no inbound port. Stop Cerebro with `docker compose down`.

Set `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_DATABASE` for the managed PostgreSQL container. Set `OLLAMA_BASE_URL` to an Ollama endpoint reachable from the containers, and ensure the configured chat and embedding models are available there. PostgreSQL is internal to the Compose network and is not published to the host by default.

## Configuration

See [.env.example](.env.example). The main settings are:

- `OBSIDIAN_VAULT_PATH`: absolute host path mounted read-only at `/vault`.
- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DATABASE`: credentials for the managed PostgreSQL container.
- `OLLAMA_BASE_URL`, `OLLAMA_CHAT_MODEL`, `EMBEDDING_MODEL`: question generation and embeddings.
- `EMBEDDING_PROVIDER`: `ollama` by default, `gemini` for Gemini API embeddings, or `mlx` for a local Apple Silicon model.
- `MLX_EMBEDDING_MODEL_PATH`: local MLX model directory when `EMBEDDING_PROVIDER=mlx`.
- `LLM_PROVIDER`: `ollama` by default, `gemini`, or `mlx` for local Gemma inference.
- `MLX_LLM_MODEL_PATH`: local MLX Gemma model directory when `LLM_PROVIDER=mlx`.
- `TELEGRAM_BOT_TOKEN`: bot token. `/start` registers a chat for reminders.
- `TELEGRAM_ALLOWED_USERS`: optional comma-separated Telegram user IDs. Empty means any Telegram user can access the bot.
- `GEMINI_API_KEY`: required for direct OGG audio evaluation. `GEMINI_CHAT_MODEL` selects its multimodal model.
- `GEMINI_EMBEDDING_MODEL`: Gemini embedding model, defaulting to `gemini-embedding-001`.

For MLX embeddings on Apple Silicon, install the optional dependency and run Cerebro locally so the model path is available to the Python process:

```sh
pip install -e '.[mlx]'
export EMBEDDING_PROVIDER=mlx
export MLX_EMBEDDING_MODEL_PATH=/Users/raj/AI/models/embeddings/qwen3-embedding-0.6b-8bit
export LLM_PROVIDER=mlx
export MLX_LLM_MODEL_PATH=/Users/raj/AI/models/llm/gemma-4-e2b
python -m app
```

The Docker image remains Ollama-oriented; MLX is not installed in the container and the macOS model paths are not mounted into it. MLX Gemma 4 supports local text and audio evaluation through `mlx-vlm`.

## Review behavior

Use `/topics` to select a due section. MCQ and MSQ are validated against their stored keys. Typed and voice short answers are evaluated against the reference answer by the configured LLM. At session end Cerebro stores an overview and the evaluation history. Satisfied sessions advance to the next interval; sessions with any unsatisfied answer return tomorrow.

## Data model

Schema initialization creates `notes`, `note_sections`, `generated_questions`, `review_sessions`, `review_answers`, `review_history`, and `telegram_users`. Vectors are stored as PostgreSQL `REAL[]` values with their model name and dimensions. Schema changes are applied on service startup.
