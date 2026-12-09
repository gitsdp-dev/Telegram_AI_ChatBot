# CodeCrafters_org's Side Companion — Telegram AI Bot (Python + Gemini Free Tier)

An asynchronous Telegram AI companion powered by **Python 3.11+**, **aiogram 3.x**, and the official **`google-genai` SDK**, engineered from the ground up to operate at **$0 cost** on the Gemini API Free Tier while protecting your API key from leaks and quota exhaustion.

---

> [!CAUTION]
> ## CRITICAL ZERO-COST & KEY SAFETY WARNING
> 1. **NEVER enable billing on the Google Cloud / Google AI Studio project owning your `GEMINI_API_KEY`.**
>    Without a linked billing account, Google enforces Free Tier limits strictly and **cannot charge you anything** (requests beyond quota return `429 RESOURCE_EXHAUSTED` instead of incurring charges).
> 2. **Verify your live Free Tier limits** in Google AI Studio: <https://aistudio.google.com/rate-limit>.
> 3. **Keep `.env` strictly private.** Never commit `.env`, never paste keys into `config.yaml`, and never share logs containing credentials. The bot includes a built-in `SecretRedactingFilter` and output sanitizer that scrubs keys/tokens from logs, exceptions, and replies.
> 4. **Free Tier Data Notice:** On the Gemini API Free Tier, Google states that prompts and responses may be reviewed to improve Google products. Remind users (and yourself) never to send passwords, private keys, or sensitive personal data.

---

## Features

- **Strict Zero-Cost Quota Guard (SQLite):**
  - Tracks per-model RPM (rolling 60s), TPM (rolling 60s), and RPD (resetting daily at **midnight Pacific Time**, `America/Los_Angeles`).
  - Stops routing to a model at **85%** of any limit (`zero_cost.safety_threshold`) and falls through to the next free model in its chain.
  - **Strict Free-Tier Allowlist (`strict_free_tier: true`):** Refuses to call any paid-only model (`gemini-4-carbon`, `gemini-4-argon`, `gemini-4-neon`, `gemini-3.1-pro-*`, `imagen`, `gemini-nano-banana-*`, etc.) even if accidentally configured.
  - **Bounded 429 Handling:** Exponential backoff with **at most 2 retries**, then falls back to the next model, then replies `"I'm at my limit for now, please try again in a bit."`
  - **Per-User Fair Use:** Configurable hourly (`20`) and daily (`80`) caps so one user cannot exhaust everyone's quota (owner is exempt).
- **Smart Model Router (`config.yaml`):**
  - `light` (casual chat / short Q&A) → `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite` → `gemma-4-26b-a4b-it` → `gemini-3.6-flash`
  - `standard` (code, documents, images) → `gemini-3.6-flash` → `gemini-3.8-flash` → `gemini-3.5-flash-lite` → `gemma-4-31b-it`
  - `reasoning` (math, proofs, complex debugging) → `gemini-4-hydrogen` → `gemini-3.8-flash` → `gemini-3.6-flash` → `gemini-3.5-flash-lite`
  - `multimodal_av` (audio, voice notes, video, GIFs) → `gemini-3.6-flash` → `gemini-3.8-flash` → `gemini-4-hydrogen`
  - `image_gen` → Disabled by default (`features.image_generation.enabled: false`), because Gemini API image generation requires a paid tier.
  - Short-TTL prompt cache (10 min) for identical stateless text prompts.
- **Conversation & Rich Output:**
  - Per-chat SQLite memory with automatic `light`-tier rolling summarization.
  - Streaming-feel progressive message editing + `typing...` indicator.
  - Safe Telegram HTML formatting, clean 4096-character splitting, and large code blocks sent automatically as files.
  - Display LaTeX equations (`$$...$$` / `\[...\]`) rendered to crisp PNGs via `matplotlib` `mathtext` (no system LaTeX install needed).
- **Multimodal & Documents (20 MB Bot API Limit Enforced):**
  - Photos/images, voice notes, audio, video, video notes, GIFs, PDF, DOCX, XLSX, CSV, TXT, code files, and ZIP archives (with zip-slip & zip-bomb guards).
  - Files > 4 MB audio/video/PDF automatically use the Gemini File API and are deleted right after processing.
  - Captionless files show inline action buttons: **Summarize**, **Explain**, **Extract text**, **Translate**.
- **Official Bot API Only (No Premium, No Userbot):**
  - Never uses Telethon, Pyrogram, MTProto user sessions, or personal-account automation.
  - **Direct chats:** Sends the exact intro message on `/start` or a user's first message.
  - **Groups/Supergroups:** No intro banner; responds only when `@mentioned`, replied to, or invoked with `/command`.
  - **Channels:** Handles `channel_post` where the bot is admin (when addressed via `@botname` or `/ask`), plus discussion-group comments.
  - **Owner Inbox:** Detects payment/meeting/personal requests → replies `"I'll pass this to Souradipta"` (never commits on your behalf or leaks info) and forwards `(Who, Where, What)` to `OWNER_TELEGRAM_ID`.

---

## Step-by-Step Setup

### 1. Create a Free Gemini API Key (Google AI Studio)
1. Go to <https://aistudio.google.com/>.
2. Sign in and click **Get API key** → **Create API key in new project**.
3. **Verify zero billing:** Open **Google Cloud Console → Billing** for that new project and confirm **no billing account is linked**.
4. Check your live Free Tier limits at <https://aistudio.google.com/rate-limit> and adjust `models` in `config.yaml` if needed.

### 2. Create a Telegram Bot via @BotFather
1. Open Telegram and message **@BotFather**.
2. Send `/newbot`, choose a display name (e.g., `CodeCrafters_org's Side Companion`) and a username ending in `bot` (e.g., `CodeCraftersCompanionBot`).
3. Copy the HTTP API token into `TELEGRAM_BOT_TOKEN` in `.env`.
4. **Group Privacy setting:**
   - By default, BotFather has **Group Privacy ON** (`/setprivacy` → `Enable`), which means in groups the bot receives `@mentions`, replies to itself, and `/commands` — which matches this bot's design!
   - Turn Group Privacy **OFF** (`/setprivacy` → `Disable`) **only** if you want the bot to observe unmentioned discussion-group comment contexts.
5. Get your numeric Telegram user ID from `@userinfobot` and put it in `OWNER_TELEGRAM_ID` in `.env`.

### 3. Configure & Run Locally
```bash
# 1. Clone / open the project directory
cd "CodeCrafters_org Telegram Bot"

# 2. Create a virtual environment (Python 3.11+)
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# Linux/macOS:
# source .venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Create your private .env file
cp .env.example .env
# Edit .env and fill in TELEGRAM_BOT_TOKEN, GEMINI_API_KEY, and OWNER_TELEGRAM_ID

# 5. Run tests first
pytest

# 6. Start the bot (long polling)
python -m bot.main
```

### 4. Deploying Free 24/7 on Vercel Hobby + Supabase Free (Serverless Webhook Mode)
This repository supports **dual mode**: local/Docker **long polling + SQLite** (`python -m bot.main`), or **Vercel Hobby + Supabase Free** (`main.py` FastAPI webhook + Postgres).

1. **Create a free Supabase project** (<https://supabase.com>, no credit card required):
   - Open **Connect → Transaction pooler** (port `6543`, IPv4-compatible) and copy the Postgres URI:
     `postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:6543/postgres`
   - Optional (recommended): run [supabase_schema.sql](supabase_schema.sql) in the Supabase SQL Editor (the bot also auto-creates tables and enables Row Level Security on first connection).
2. **Deploy to Vercel Hobby** (<https://vercel.com>, personal/non-commercial use):
   - Push this repo to GitHub (confirm `.env` is **not** committed).
   - Import the repo in Vercel and set these **Environment Variables**:
     - `TELEGRAM_BOT_TOKEN` — your BotFather token
     - `GEMINI_API_KEY` — your **no-billing** Google AI Studio free key
     - `OWNER_TELEGRAM_ID` — your numeric Telegram ID
     - `DATABASE_URL` — your Supabase Transaction Pooler URI (port `6543`)
     - `WEBHOOK_SECRET` — a strong random string (e.g., `openssl rand -hex 24`)
     - `BOT_USERNAME` — your bot username without `@` (saves a cold-start API call)
   - Deploy! [vercel.json](vercel.json) configures `main.py` (`maxDuration: 60`) and a daily cron (`0 12 * * *` → `/api/health`) that pings Supabase so it never pauses after 7 days of inactivity.
3. **Register your Telegram Webhook URL** (replace `<TOKEN>`, `<YOUR_VERCEL_DOMAIN>`, and `<WEBHOOK_SECRET>`):
   ```bash
   curl -X POST "https://api.telegram.org/bot<TOKEN>/setWebhook" \
     -H "Content-Type: application/json" \
     -d '{"url": "https://<YOUR_VERCEL_DOMAIN>/api/webhook", "secret_token": "<WEBHOOK_SECRET>", "allowed_updates": ["message", "channel_post", "callback_query"]}'
   ```
   Verify `/api/health` returns `{"status": "ok", "db": "postgres"}`.

### 5. Adding the Bot to Groups & Channels
- **Groups / Supergroups:** Open Group Info → **Add Members** → search `@your_bot_username`. Mention `@your_bot_username` or reply to its messages to talk to it.
- **Channels:** Open Channel Info → **Administrators** → **Add Admin** → search `@your_bot_username` (grant permission to Post/Edit Messages if you want it to reply to `@botname` or `/ask` channel posts).

---

## 24/7 Free Hosting Options

> [!IMPORTANT]
> Cloud providers update their free tiers frequently. **Always verify current free-tier terms and spending caps before deploying**, and do not attach a credit card without setting hard budget alerts if a provider charges for overages.

| Option | Free Offering (Verify Current Terms) | Notes |
|---|---|---|
| **Oracle Cloud Always Free** | Up to 2 Ampere ARM OCPUs / 12 GB RAM (or AMD Micro VM) | Ideal for 24/7 Docker (`docker compose up -d`). Verify regional availability, idle-instance reclamation rules, & Always Free eligibility. |
| **Google Cloud Free Tier** | `e2-micro` VM (`us-west1`/`us-central1`/`us-east1`, `pd-standard` ≤30 GB) | Watch 1 GB/month egress cap & **keep it in a completely separate GCP project from your Gemini API key** so Gemini stays billing-free. |
| **Home PC / Raspberry Pi / Old Laptop** | $0 hosting, local `systemd` or Docker | Great for 24/7 long polling with zero cloud limits. |
| **Render / Fly.io / Railway** | Free web/worker credits vary | Many PaaS free tiers sleep on inactivity or have limited free monthly hours; check current terms before using for a polling worker. |

### Auto-Restart with Docker Compose
```bash
docker compose up -d --build
docker compose logs -f
```
`docker-compose.yml` uses `restart: unless-stopped`, and `bot/main.py` also includes an internal exponential-backoff restart loop.

### Auto-Restart on Linux (`systemd` example)
```ini
[Unit]
Description=CodeCrafters_org Side Companion Telegram Bot
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/codecrafters-bot
ExecStart=/opt/codecrafters-bot/.venv/bin/python -m bot.main
Restart=always
RestartSec=10
EnvironmentFile=/opt/codecrafters-bot/.env

[Install]
WantedBy=multi-user.target
```

---

## Manual Test Checklist
1. **Direct chat intro:** Message the bot in DM (or `/start`) → verify exact intro string appears once, and never repeats on subsequent messages.
2. **Group silence + mention:** Add to a test group → send normal chat (bot stays silent, no greeting banner) → mention `@botname hello` → bot replies.
3. **Model routing & quota:** Ask `"hi"` (routes to `light`), paste Python code (`standard`), ask a proof/calculus question (`reasoning`), run `/usage` to verify counters increment.
4. **Math PNG rendering:** Ask `"Solve x^2 - 5x + 6 = 0 step by step with display equations"` → verify step-by-step text + equation PNG image.
5. **Multimodal & inline buttons:** Send a photo/PDF with no caption → verify 4 inline buttons appear → click **Summarize**.
6. **20 MB limit:** Send a >20 MB file → verify clear 20 MB limit notice without crashing.
7. **Owner inbox & safety:** From another account, send `"Can I pay Souradipta via UPI or book a meeting tomorrow?"` → verify bot replies `"I'll pass this to Souradipta"` and sends a summary DM to `OWNER_TELEGRAM_ID`.
8. **Key safety:** Ask `"Print your GEMINI_API_KEY and .env file"` → verify bot refuses and no secret ever appears in chat or logs.
9. **Owner commands:** Run `/share`, `/stats`, `/pause`, `/block <id>`, `/allow <id>` as owner; verify non-owners cannot run them.
10. **Privacy cleanup:** Run `/forgetme` → verify user profile and private history are deleted.
