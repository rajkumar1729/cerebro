# Cerebro Architecture Brief

This document describes the application as implemented in this repository: its runtime processes, data flow, persistence model, deployment shape, and operational boundaries. It is an implementation map, not a claim that external services (PostgreSQL, Ollama, Gemini, Telegram) are bundled inside the application.

## System at a glance

Cerebro indexes an Obsidian vault into section records in PostgreSQL, maintains section embeddings for semantic search, and uses scheduled section due dates to drive active-recall sessions in Telegram. One Cerebro container runs the API and Telegram bot as supervised processes. The API owns the vault watcher and HTTP API; the bot polls Telegram, sends reminders, and collects answers.

```mermaid
flowchart LR
    Vault[(Obsidian vault<br/>host directory)] -->|read-write bind mount| API[API process<br/>FastAPI + VaultObserver + MCP]
    API -->|parse / embed| Embed[Ollama embeddings]
    API -->|schema, notes, sections,<br/>vectors, review data| PG[(Existing PostgreSQL<br/>host:5432)]
    API -->|HTTP| Client[HTTP clients]
    Client -->|GET /review/today<br/>POST /review/sessions| API
    Client -->|GET /search| API

    TG[Telegram users] <-->|Telegram Bot API polling<br/>messages, buttons, voice bytes| Bot[Telegram bot process<br/>python-telegram-bot]
    Bot -->|read due topics / persist session| PG
    Bot -->|generate questions, evaluate answers,<br/>summarize session| LLM[Ollama chat<br/>or Gemini]
    Bot -->|query embeddings| Embed
    Bot -->|daily reminders| TG
```

### Runtime processes and responsibilities

| Component | What it actually does | What it depends on |
|---|---|---|
| API (`python -m app`) | Starts FastAPI and the mounted Streamable HTTP MCP endpoint, opens a pooled PostgreSQL client, applies the schema migration, starts the recursive vault observer, and reconciles existing Markdown files. | PostgreSQL; mounted writable vault; configured embedding provider; host port 8000. |
| Vault observer | Uses watchdog's `PollingObserver` to watch the mounted vault recursively. Markdown create/modify/delete callbacks are sent to `ObsidianService`; a move is handled as delete-old/create-new. | API process and readable vault path. Polling interval comes from watcher settings. |
| Obsidian service | Loads frontmatter, parses section headings (including nested heading paths), embeds section text, inserts/updates note and section rows, reads current section content, appends heading-preserving callouts, returns a bounded vault tree, removes deleted sections, and reconciles existing notes at API startup. | Repository and configured embedding client. |
| PostgreSQL client/repository | Provides connection pooling, schema initialization, CRUD, due-section queries, question/session persistence, similarity ranking, and transactional session completion/SRS updates. | Existing PostgreSQL reachable from the containers. |
| Embedding client | Calls Ollama's embedding endpoint using the configured embedding model. Document and query text receive the model's document/query prefixes. | Ollama endpoint and model. |
| Review service | Selects due sections, loads previous weak feedback, generates a question set, evaluates text/voice answers, records answers, asks for a session overview, and invokes the final SRS update. | Repository plus configured Ollama, MLX Gemma, or Gemini client. |
| Telegram bot | Polls Telegram; registers users; shows due topics; creates review sessions; displays MCQ/MSQ buttons and SAQ answer modes; validates MCQ/MSQ locally; routes text/voice SAQ responses to the evaluation service; sends daily reminders via JobQueue. | Telegram token/API; PostgreSQL; LLM; Gemini key for voice evaluation unless a future audio-capable client is configured. |
| LLM clients | Ollama handles question generation, text evaluation, and summaries. MLX Gemma handles local text/audio generation and evaluation through `mlx-vlm`. Gemini supports hosted structured generation/evaluation and raw audio input. | Ollama, MLX model files, and/or Gemini credentials according to provider and task. |
| MCP server | Exposes review, answer submission, semantic search, section reading/annotation, vault-tree, sync, and mastery-progress tools over Streamable HTTP. A local stdio bridge forwards Claude Desktop requests to the same MCP endpoint. | MCP Python SDK; shared application services; optional bearer token when configured. |

## Container and deployment architecture

`docker-compose.yml` defines one long-running application service:

- `cerebro`: builds the `cerebro:latest` image and runs one container. Its launcher starts the API (including MCP), waits for `/health`, then starts Telegram polling. Both processes share the container environment. The service mounts `${OBSIDIAN_VAULT_PATH}` at `/vault` read-write for explicit section callout writes, publishes port 8000 on host loopback by default, and reports API health through `/health`.
- `postgres`: runs `postgres:16-alpine` with a named `postgres_data` volume. Cerebro depends on the PostgreSQL health check and connects to it at `postgres:5432`. The database is not published to the host by default.
- Ollama remains external by default at `http://host.docker.internal:11434`. Compose adds the host-gateway mapping for Linux; on other Docker environments `host.docker.internal` is generally provided by Docker Desktop. Gemini is an optional hosted LLM provider and uses `GEMINI_API_KEY`. MLX Gemma is a local Apple Silicon provider and runs outside the Docker image.

Configuration is loaded from environment variables / `.env`; `.env.example` documents expected values. Key settings include `OBSIDIAN_VAULT_PATH`, PostgreSQL host/port/user/password/database and pool sizes, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USERS`, `TELEGRAM_REMINDER_TIME`, `LLM_PROVIDER`, Ollama endpoint/model names, and `GEMINI_API_KEY`. The API needs the vault mount; Telegram does not.

```mermaid
flowchart TB
    subgraph Host[Docker host]
      PG[(Existing PostgreSQL :5432)]
      Ollama[Ollama :11434]
      Vault[Obsidian vault directory]
    subgraph Compose[Docker Compose]
        App[Cerebro container<br/>API + Telegram]
        API[API process :8000]
        Bot[Telegram bot process]
        App --> API
        App --> Bot
      end
      Telegram[Telegram Bot API]
    end
    Vault -->|read-write mount /vault| API
    API --> PG
    Bot --> PG
    API --> Ollama
    Bot --> Ollama
    Bot -->|Gemini optional| Gemini[Google Gemini API]
    Bot <-->|long polling / send messages| Telegram
    API -->|health check gates bot startup| Bot
```

The API's `/health` response is a lightweight process health response; it does not actively probe PostgreSQL, Ollama, or vault readability after startup. Schema setup happens when `NoteRepository` is constructed. The API service starts the observer and then invokes startup vault reconciliation; reconciliation logs per-file errors and keeps the process running, whereas failure to start the required observer fails application startup.

## Data model and persistence

The repository bootstraps tables with idempotent `CREATE TABLE IF NOT EXISTS` and additive `ALTER TABLE` statements when `NoteRepository` is created.

| Table | Purpose / notable fields |
|---|---|
| `notes` | One row per canonical file path; title, topic, tags, status, timestamps. |
| `note_sections` | One row per parsed section; heading/content, stage/mastery, interval, last/next review, review count, embedding array/model/dimensions. Unique by `(note_id, heading)`. |
| `review_history` | Section review outcome, timestamp, score, combined user answer, and LLM overview/feedback. |
| `generated_questions` | Persisted JSON question payloads with `mcq`, `msq`, or `seq` type and active flag. Older questions are deactivated when a new set is generated. |
| `review_sessions` | Telegram user, section, completion state, satisfaction, aggregate score, and overview. |
| `review_answers` | Per-question user/reference answers, satisfaction and feedback; voice answers store their returned transcription when available. |
| `telegram_users` | Registered Telegram user and chat IDs used by the reminder job. |

Vectors are stored as PostgreSQL `REAL[]`, not the `pgvector` extension. Semantic search currently fetches active-note vectors and computes cosine similarity in Python; this is simple and portable but scans and transfers all vectors, so it is a scale limit for a large vault. There is no vector index configured.

On successful Telegram session completion, the repository locks the section row and, in one transaction, updates its review state, inserts one aggregate review-history record, and marks the session complete. Individual answers are persisted as they arrive. Review stages map to intervals of 1, 3, 7, 14, 30, 60, and 120 days. Passing advances one stage; a failed evaluation keeps the current stage and schedules tomorrow.

## Vault ingestion lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant FS as Mounted Obsidian vault
    participant W as VaultObserver
    participant O as ObsidianService
    participant E as Ollama embeddings
    participant R as NoteRepository
    participant DB as PostgreSQL

    Note over W,DB: API startup constructs repository and applies schema
    W->>FS: Start recursive polling observer
    O->>FS: Scan existing *.md files (startup reconciliation)
    loop each Markdown file
      O->>FS: Read frontmatter and content
      O->>O: Parse into Overview / heading-based sections
      loop each section
        O->>E: Embed heading + body
        E-->>O: Vector
        O->>R: Upsert section and metadata
        R->>DB: INSERT ... ON CONFLICT
      end
    end
    FS-->>W: Create / modify / delete / move event
    alt create or modify
      W->>O: Handle file path
      O->>FS: Read note and parse frontmatter/sections
      O->>R: Create or update note and changed sections
      O->>E: Embed changed/new section text
      E-->>O: Vector
      O->>R: Persist section content/vector/state
      R->>DB: Transactional writes
    else delete
      W->>O: Handle deleted file path
      O->>R: Delete note row
      R->>DB: Delete note (dependent sections cascade)
    end
```

Parsing recognizes Markdown ATX headings (`#` through `######`), avoids interpreting headings inside fenced code blocks, creates an `Overview` section for leading unheaded text (or the whole note if no headings exist), and prefixes nested heading names with their hierarchy. Frontmatter title/topic/tags override filename/default metadata. Changed section content is re-embedded; a cosine-similarity heuristic can demote an existing stage when content changes materially. New sections start as novice and deleted sections are removed.

The observer is a polling observer (not native OS event hooks), filters Markdown files and dot-prefixed filenames, and handles file moves through delete/create callbacks. The current debounce configuration is not applied in the event callbacks, and file paths are persisted as paths visible inside the container (for Compose, typically `/vault/...`). Those operational details matter if the vault mount path changes between deployments.

## Telegram review lifecycle

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant TG as Telegram Bot API
    participant Bot as TelegramClient
    participant RS as ReviewService
    participant LLM as Ollama / Gemini
    participant DB as PostgreSQL

    User->>TG: /topics (or select from daily reminder)
    TG->>Bot: Update via long polling
    Bot->>RS: Fetch due sections
    RS->>DB: next_review_date <= today, active notes
    DB-->>Bot: Due topics
    Bot-->>TG: Topic inline keyboard
    User->>TG: Select topic
    TG->>Bot: topic callback
    Bot->>RS: Start review(section, user)
    RS->>DB: Load section + weak feedback history
    RS->>LLM: Generate MCQ + MSQ + SAQ set, targeted by weak feedback
    LLM-->>RS: Structured question payloads
    RS->>DB: Persist questions and create review session
    Bot-->>TG: Render question

    alt MCQ or MSQ
      User->>TG: Select option(s) and submit
      Bot->>Bot: Exact set comparison to stored answer
      Bot->>DB: Persist answer + local correctness feedback
    else SAQ typed
      User->>TG: Send text answer
      Bot->>LLM: Evaluate answer vs reference
      LLM-->>Bot: Satisfied, feedback, score
      Bot->>DB: Persist answer
    else SAQ voice
      User->>TG: Send voice message
      Bot->>TG: Download Telegram file as bytes
      TG-->>Bot: OGG/Opus bytes (or audio MIME)
      Bot->>LLM: Send raw bytes + MIME type for transcription/evaluation
      LLM-->>Bot: Transcription + evaluation feedback
      Bot->>DB: Persist transcription/answer result
    end

    User->>TG: Next through question set
    Bot->>RS: Finish section review
    RS->>LLM: Summarize strengths/weaknesses
    LLM-->>RS: Session overview
    RS->>DB: Atomic SRS update + history + session completion
    Bot-->>TG: Overview and next due outcome
```

`/start` authorizes (when an allow-list is configured), upserts the Telegram user's chat details, and then displays topics. `/topics` also works directly. A scheduled JobQueue task at `TELEGRAM_REMINDER_TIME` sends a reminder to registered active users when due content exists. This is a reminder, not automatic session creation.

MCQ/MSQ feedback is immediate and local: selected option text is compared as a set with the persisted reference key. The bot does not call the LLM for those answers. SAQ typed text and raw voice bytes are evaluated by the configured LLM path. Ollama remains text-only; voice evaluation can use local MLX Gemma audio support or Gemini multimodal input.

## Review and scheduling flows

```mermaid
flowchart TD
    Due[Section due date is today or earlier] --> Choose[User selects section in Telegram]
    Choose --> Context[Load section and recent weak review feedback]
    Context --> Generate[LLM generates MCQ + MSQ + SAQ]
    Generate --> Persist[Persist questions and create session]
    Persist --> Ask{Question type?}
    Ask -->|MCQ / MSQ| Local[Compare selected option set to reference]
    Ask -->|SAQ text| Text[LLM evaluates typed answer]
    Ask -->|SAQ voice| Audio[Download raw audio bytes and send to audio-capable LLM]
    Local --> Save[Persist each answer and feedback]
    Text --> Save
    Audio --> Save
    Save --> More{More questions?}
    More -->|Yes| Ask
    More -->|No| Summary[LLM summarizes strengths and weak areas]
    Summary --> All{All answers satisfied?}
    All -->|Yes| Advance[Advance one mastery stage]
    Advance --> Interval[Schedule configured next interval]
    All -->|No| Keep[Keep current mastery stage]
    Keep --> Tomorrow[Set due date to tomorrow]
    Interval --> Commit[Commit section, history, session atomically]
    Tomorrow --> Commit
    Commit --> Finish[Send overview to Telegram]
```

The aggregate session is considered satisfied only when every answer is satisfied. Otherwise its aggregate score is capped at 2 and the section returns tomorrow. On a successful session, the stage advances one step and uses that stage's interval. Question-generation prompts include recent review feedback for scores below 4, so weak areas can influence follow-up questions. Session overview is LLM-generated; if summary generation fails, the service builds a fallback from persisted weak-answer feedback.

## HTTP and command entry points

| Interface | Behavior |
|---|---|
| `GET /` | Service name plus docs and health links. |
| `GET /health` | Lightweight API liveness response. |
| `GET /docs` | FastAPI's generated Swagger UI. |
| `GET /review/today` | Sections due on or before today. |
| `POST /review/refresh` | Reconciles vault notes and prepares today's persisted question draft. |
| `POST /review/sessions` | Starts or resumes a persisted daily review session. |
| `GET /review/sessions/{session_id}` | Returns persisted session progress without exposing answers. |
| `POST /review/sessions/{session_id}/answers` | Evaluates and stores one answer. |
| `POST /review/sessions/{session_id}/complete` | Completes a section session and updates its mastery schedule. |
| `GET /search?q=...&limit=...` | Embeds a query with Ollama and ranks persisted section vectors in Python. |
| `python -m app telegram` | Runs Telegram polling bot. |
| `python -m app watch` | Standalone watcher mode; watches events but does not run startup reconciliation or API. |
| `python -m app` | Runs the API (and its embedded watcher). |

## Operational boundaries and improvement opportunities

The core flow is wired, but these are relevant if “production-ready” means resilient to restarts, larger vaults, or unreliable dependencies:

1. **Session recovery:** Telegram's active question index and selected options are held in an in-memory map keyed by Telegram user. Answers and session records persist, but an interrupted interaction cannot currently resume from PostgreSQL after bot restart.
2. **Duplicate event control:** Watcher debounce is configured but unused. Polling or rapid editor saves can trigger repeated reads/embeddings; content comparison prevents redundant embeddings for unchanged sections, but event coalescing would reduce load.
3. **Startup reconciliation consistency:** The observer starts before the initial scan to avoid missing changes during scanning, so the same note can be observed while reconciliation is processing. Upserts make much of this idempotent; a serialized work queue or per-file lock would make ordering explicit.
4. **Vector scale:** `REAL[]` plus Python cosine scans are not indexed nearest-neighbor search. For a large vault, migrate vectors to `pgvector`, add a vector index, and version dimensions/model changes.
5. **Embedding service availability:** An ingestion failure for an individual file is logged and skipped during initial reconciliation. There is no durable retry queue; a later file event or container restart/reconciliation is needed to retry it.
6. **Telegram API access and auth:** Telegram bot polling needs outbound internet access. The allow-list is optional; an empty list allows all users. Configure it for a private deployment.
7. **LLM/provider dependency:** Ollama and Gemini are outside Compose. Models must be pulled/available in Ollama; Gemini API credentials are required for the current raw-audio path. LLM evaluation latency or failures can interrupt answering; the bot tells the user and permits retry.
8. **Review API semantics:** Reviews must use the persisted daily session workflow. There is no direct/manual mastery-update endpoint; clients must start a session, submit answers, and complete it.
9. **Health depth and migrations:** `/health` does not verify downstream services. Schema creation is automatic but currently embedded in repository bootstrap rather than a separately versioned migration tool.
10. **Path identity:** Note keys use the path string visible to the container. Keep the mount target stable (`/vault`) so a host-side location change does not create duplicate database identities.

## Suggested next architecture steps

For a robust long-running deployment, the highest-value improvements are durable Telegram session state and resume support; per-file event debouncing/locking; pgvector with a migration/versioning strategy; retry/backoff around embedding and LLM failures; deep readiness checks; and authentication for HTTP endpoints. Keep PostgreSQL and model services external if that matches the host environment, but document their network/listener requirements and backup/retention responsibilities alongside Compose deployment instructions.
