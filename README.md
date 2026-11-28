# Perfume Recipe Generator (Alcohol Base)

A small Flask web app that generates a custom **alcohol-base** perfume recipe from a scent prompt and your desired bottle volume. Backed by any **OpenAI-compatible chat completions** endpoint.

The result returns four standard-strength variants of the same blend — same ingredient ratios, just different splits between fragrance concentrate and perfumer's alcohol:

| Variant               | Concentrate | Alcohol |
| --------------------- | ----------: | ------: |
| Eau de Cologne (EDC)  |         5 % |    95 % |
| Eau de Toilette (EDT) |        10 % |    90 % |
| Eau de Parfum (EDP)   |        20 % |    80 % |
| Parfum / Extrait      |        30 % |    70 % |

## Files
```
perfume-recipe/
├── app.py                  # Flask app + recipe logic
├── templates/index.html    # UI (single page)
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .env.example            # Copy to .env and fill in
└── .env                    # Your secrets (gitignored)
```

## Setup

1. Edit `.env`:
   ```
   AI_MODEL_URL=https://your-endpoint/v1/chat/completions
   AI_TOKEN=sk-...
   AI_MODEL_NAME=gpt-4o-mini     # or llama3.1, qwen2.5, etc.
   FLASK_SECRET_KEY=any-random-string
   ```
   Endpoint examples:
   - **OpenAI**: `https://api.openai.com/v1/chat/completions`
   - **Ollama**: `http://host.docker.internal:11434/v1/chat/completions`
   - **LM Studio**: `http://host.docker.internal:1234/v1/chat/completions`
   - **vLLM**: `http://host.docker.internal:8000/v1/chat/completions`

2. Run:
   ```bash
   docker compose up --build
   ```

3. Open http://localhost:5000

## How it works
- User enters a scent prompt (`"cozy autumn"`, `"Tom Ford Oud Wood"`, `"fresh linen"`, etc.) and a bottle volume in ml.
- The app sends a strict system prompt to the AI asking for a JSON recipe with 3-6 ingredients and proper top/heart/base note ratios (these ratios are within the fragrance concentrate, not the bottle as a whole).
- The AI's JSON is parsed and validated. For each of the four standard strengths above, the app computes:
  - **Fragrance concentrate** per ingredient: `volume_ml × fragrance_percent × ingredient_share`
  - **Perfumer's alcohol** for the bottle: `volume_ml × (1 - fragrance_percent)`

Example output for 30 ml "cozy autumn":
```
Eau de Parfum (20% concentrate):
  Bergamot Essential Oil    25.0%   1.500 ml
  Rose Absolute             35.0%   2.100 ml
  Sandalwood Essential Oil  40.0%   2.400 ml
  + Perfumer's alcohol      80%     24.000 ml
```

## Public recipes

Saved recipes are public. Everyone sees every recipe in the community list — there is no per-user privacy filter. Anyone can delete any saved recipe (useful for moderation).

## Local dev (without Docker)
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

## Customizing
- **Strengths**: edit `BLEND_STRENGTHS` in `app.py` to add or change concentration levels (each entry is `(key, label, fragrance_percent)`).
- **System prompt**: edit `SYSTEM_PROMPT` in `app.py` to constrain the recipe style.
