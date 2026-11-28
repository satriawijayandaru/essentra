"""Perfume recipe generator - Flask web app backed by an OpenAI-compatible AI."""
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv
from flask import (
    Flask,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

load_dotenv()

# ---- Logging ----
# Single logger, human-readable timestamps. Use logging.getLogger so docker logs
# pick everything up via Flask's default handler when running under gunicorn /
# `python app.py` (which routes stdout to the container log driver).
logger = logging.getLogger("perfume-recipe")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.addHandler(handler)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me")

# ---- Authentication ----
# A single static account, configured entirely through environment variables
# (set in docker-compose.yml). Sessions are signed cookies handled by Flask;
# no user database and no registration flow.
AUTH_USERNAME = os.getenv("APP_USERNAME", "admin").strip()
AUTH_PASSWORD = os.getenv("APP_PASSWORD", "").strip()
# How long a login lasts. Default 7 days; set to e.g. "12" for 12 hours.
_session_hours = os.getenv("APP_SESSION_HOURS", "168").strip()
try:
    _session_lifetime = timedelta(hours=float(_session_hours))
except ValueError:
    _session_lifetime = timedelta(days=7)
app.permanent_session_lifetime = _session_lifetime
# Send the session cookie only over HTTPS. Off by default because the app is
# normally reached over plain HTTP on a LAN; enable behind a TLS proxy.
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.getenv(
    "APP_COOKIE_SECURE", "false"
).strip().lower() in {"1", "true", "yes", "on"}


def _safe_next_url(raw: str | None) -> str:
    """Return ``raw`` only if it is a local path, else '/' (open-redirect guard)."""
    if not raw:
        return "/"
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc or not raw.startswith("/"):
        return "/"
    # Protocol-relative '//evil.example' would also pass startswith('/').
    if raw.startswith("//") or raw.startswith("/\\"):
        return "/"
    return raw


def login_required(view):
    """Require a signed-in session. API calls get 401 JSON, pages redirect."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("logged_in"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required."}), 401
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)

    return wrapped


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = _safe_next_url(
        request.values.get("next") or request.args.get("next")
    )
    if request.method == "GET":
        if session.get("logged_in"):
            return redirect(next_url)
        return render_template("login.html", error=None, next_url=next_url)

    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""

    if not AUTH_PASSWORD:
        # Fail loudly instead of accepting any password.
        logger.error(
            "Login attempted but APP_PASSWORD is not configured. "
            "Set APP_USERNAME/APP_PASSWORD in docker-compose.yml."
        )
        return (
            render_template(
                "login.html",
                error="Server auth is not configured (APP_PASSWORD is unset).",
                next_url=next_url,
            ),
            503,
        )

    # Constant-time comparison on both fields to avoid leaking which one failed.
    user_ok = hmac.compare_digest(username, AUTH_USERNAME)
    pass_ok = hmac.compare_digest(password, AUTH_PASSWORD)
    if not (user_ok and pass_ok):
        logger.warning("Failed login attempt for user=%r from %s", username, request.remote_addr)
        time.sleep(0.4)  # small throttle against brute force
        return (
            render_template(
                "login.html",
                error="Invalid username or password.",
                next_url=next_url,
            ),
            401,
        )

    session.clear()
    session["logged_in"] = True
    session["user"] = username
    session.permanent = True
    logger.info("User %r logged in from %s", username, request.remote_addr)
    return redirect(next_url)


@app.route("/logout", methods=["GET", "POST"])
def logout():
    user = session.get("user")
    session.clear()
    if user:
        logger.info("User %r logged out", user)
    return redirect(url_for("login"))


# Alcohol-base perfume strengths. Each entry is (key, label, fragrance_percent)
# — the percentage of the bottle that is fragrance concentrate; the rest is
# perfumer's alcohol (ethanol). Values track the industry-standard ranges:
# EDC ~5%, EDT ~10%, EDP ~15-20%, Parfum/Extrait ~25-40%.
BLEND_STRENGTHS: list[tuple[str, str, float]] = [
    ("edc", "Eau de Cologne", 0.05),
    ("edt", "Eau de Toilette", 0.10),
    ("edp", "Eau de Parfum", 0.20),
    ("parfum", "Parfum / Extrait", 0.30),
]

# Persistent storage (SQLite). Override via RECIPES_DB env var if needed.
DATA_DIR = Path(os.getenv("RECIPES_DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.getenv("RECIPES_DB", str(DATA_DIR / "recipes.db")))

# sqlite3 connections aren't safe to share across threads; lock per write.
_db_lock = threading.Lock()


def get_db() -> sqlite3.Connection:
    """Return a per-request SQLite connection with row factory set."""
    if "db" not in g:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    """Create the recipes table if it doesn't exist, and migrate older schemas.

    Recipes are PUBLIC — every visitor sees every saved recipe. The
    ``device_id`` column is kept only for analytics/audit (who saved it) and is
    no longer used to filter reads.

    Older schemas declared ``device_id TEXT NOT NULL``. Since the new save flow
    doesn't require a device id, we detect that constraint and rebuild the
    table (copying any existing rows) so old databases keep working.
    """
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS recipes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT,
                    name TEXT NOT NULL,
                    vibe TEXT,
                    scent_input TEXT NOT NULL,
                    available_oils TEXT,
                    total_ml REAL NOT NULL,
                    use_only_owned INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_recipes_created "
                "ON recipes(created_at DESC)"
            )

            # Inspect actual schema for migrations.
            col_rows = list(
                conn.execute("PRAGMA table_info(recipes)").fetchall()
            )
            cols = {row[1] for row in col_rows}
            notnull_cols = {
                row[1] for row in col_rows if row[3] == 1  # notnull==1
            }

            # 1. Forward-compatible migration: older DBs lacked use_only_owned.
            if "use_only_owned" not in cols:
                conn.execute(
                    "ALTER TABLE recipes "
                    "ADD COLUMN use_only_owned INTEGER NOT NULL DEFAULT 0"
                )

            # 2. Relax NOT NULL on device_id (legacy schema enforced NOT NULL,
            #    but the new save flow doesn't supply a device id).
            if "device_id" in notnull_cols:
                logger.warning(
                    "Migrating recipes table: dropping NOT NULL on device_id."
                )
                # Recreate the table to change the column nullability — the
                # portable SQLite way since ALTER TABLE can't drop NOT NULL.
                conn.execute(
                    "ALTER TABLE recipes RENAME TO recipes__legacy_notnull"
                )
                conn.execute(
                    """
                    CREATE TABLE recipes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT,
                        name TEXT NOT NULL,
                        vibe TEXT,
                        scent_input TEXT NOT NULL,
                        available_oils TEXT,
                        total_ml REAL NOT NULL,
                        use_only_owned INTEGER NOT NULL DEFAULT 0,
                        payload_json TEXT NOT NULL,
                        created_at INTEGER NOT NULL
                    )
                    """
                )
                # Copy data. Use INSERT...SELECT with explicit column order so
                # we don't depend on the legacy table having
                # ``use_only_owned`` (it didn't, but the new table expects 0).
                conn.execute(
                    """
                    INSERT INTO recipes (
                        id, device_id, name, vibe, scent_input,
                        available_oils, total_ml, use_only_owned,
                        payload_json, created_at
                    )
                    SELECT
                        id, device_id, name, vibe, scent_input,
                        available_oils, total_ml, 0,
                        payload_json, created_at
                    FROM recipes__legacy_notnull
                    """
                )
                conn.execute("DROP TABLE recipes__legacy_notnull")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_recipes_created "
                    "ON recipes(created_at DESC)"
                )

            conn.commit()
        finally:
            conn.close()


# Run schema creation at import time so the very first request is ready.
init_db()


# ---- Brand catalog ----
# A small built-in list of well-known fragrances with their published note
# pyramids. Used by GET /api/brands and rendered on the dashboard so users
# can compare the AI's interpretation against the brand's official notes.
DATA_ROOT = Path(__file__).parent
BRANDS_PATH = DATA_ROOT / "data" / "brands.json"


def _load_brands() -> list[dict]:
    """Load the brand catalog from disk, returning [] if missing/malformed."""
    try:
        with open(BRANDS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return data
        logger.error("Brand catalog is not a JSON array: %s", BRANDS_PATH)
        return []
    except FileNotFoundError:
        logger.warning("Brand catalog not found at %s", BRANDS_PATH)
        return []
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Could not load brand catalog: %s", exc)
        return []


BRAND_CATALOG: list[dict] = _load_brands()


def _brand_matches_query(brand_entry: dict, query: str) -> bool:
    """True if any of the entry's name/aliases contain the query (or vice-versa)."""
    q = query.strip().lower()
    if not q:
        return True  # no query -> return all (used for the full list)
    haystacks = [
        (brand_entry.get("name") or "").lower(),
        (brand_entry.get("brand") or "").lower(),
        (brand_entry.get("name") or "").lower() + " " + (brand_entry.get("brand") or "").lower(),
    ]
    for alias in brand_entry.get("aliases") or []:
        haystacks.append(str(alias).lower())
    # Match if q is contained in any haystack, OR any haystack is contained in q
    # (so typing "tom ford oud wood" finds "Tom Ford - Oud Wood").
    for h in haystacks:
        if q in h or h in q:
            return True
    return False


DEVICE_COOKIE = "device_id"


def get_device_id() -> str:
    """Return the current device's stable ID, minting one if missing.

    The ID is stored in an HTTP cookie. flask.make_response is used in the
    endpoints to set the cookie on first contact.
    """
    did = request.cookies.get(DEVICE_COOKIE)
    if did:
        return did
    return secrets.token_urlsafe(16)


def save_recipe(
    scent_input: str,
    available_oils: list[str],
    total_ml: float,
    recipe: dict,
    use_only_owned: bool = False,
) -> int:
    """Persist a recipe. Recipes are PUBLIC — visible to every visitor.

    Returns the new recipe's row id.
    """
    payload_json = json.dumps(recipe, ensure_ascii=False)
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            cur = conn.execute(
                """
                INSERT INTO recipes
                    (name, vibe, scent_input, available_oils,
                     total_ml, use_only_owned, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    recipe.get("name") or "Untitled Blend",
                    recipe.get("vibe") or "",
                    scent_input,
                    json.dumps(available_oils, ensure_ascii=False),
                    total_ml,
                    1 if use_only_owned else 0,
                    payload_json,
                    int(time.time()),
                ),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def list_recipes() -> list[dict]:
    """Return summary rows for ALL recipes (public, no device filter)."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, name, vibe, scent_input, available_oils,
                   total_ml, use_only_owned, created_at
            FROM recipes
            ORDER BY created_at DESC, id DESC
            """
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        oils = []
        if r["available_oils"]:
            try:
                oils = json.loads(r["available_oils"])
            except json.JSONDecodeError:
                oils = []
        out.append(
            {
                "id": r["id"],
                "name": r["name"],
                "vibe": r["vibe"] or "",
                "scent_input": r["scent_input"],
                "available_oils": oils,
                "total_ml": r["total_ml"],
                "use_only_owned": bool(r["use_only_owned"]),
                "created_at": r["created_at"],
            }
        )
    return out


def get_recipe(recipe_id: int) -> dict | None:
    """Fetch a single recipe (with full payload). No device filter — public."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT id, name, vibe, scent_input, available_oils,
                   total_ml, use_only_owned, payload_json, created_at
            FROM recipes
            WHERE id = ?
            """,
            (recipe_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload_json"])
    except json.JSONDecodeError:
        payload = {}
    oils = []
    if row["available_oils"]:
        try:
            oils = json.loads(row["available_oils"])
        except json.JSONDecodeError:
            oils = []
    return {
        "id": row["id"],
        "name": row["name"],
        "vibe": row["vibe"] or "",
        "scent_input": row["scent_input"],
        "available_oils": oils,
        "total_ml": row["total_ml"],
        "use_only_owned": bool(row["use_only_owned"]),
        "created_at": row["created_at"],
        "recipe": payload,
    }


def delete_recipe(recipe_id: int) -> bool:
    """Delete a recipe by id. No device filter — any recipe can be removed."""
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            cur = conn.execute(
                "DELETE FROM recipes WHERE id = ?",
                (recipe_id,),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

SYSTEM_PROMPT = """You are a master perfumer who specializes in custom alcohol-based \
fragrance blends (perfumer's alcohol / ethanol base). You always reply with a \
single JSON object and nothing else.

The JSON object must have exactly this shape:
{
  "name": "<short creative blend name>",
  "vibe": "<one sentence describing the mood/feel>",
  "ingredients": [
    {"name": "<fragrance oil or absolute name>", "ratio_percent": <number 0-100>},
    ...
  ],
  "top_notes": ["<ingredient name>", ...],
  "mid_notes": ["<ingredient name>", ...],
  "base_notes": ["<ingredient name>", ...]
}

Rules:
- Return 3 to 6 ingredients total. These are the FRAGRANCE CONCENTRATE only —
  the rest of the bottle (the carrier) is perfumer's alcohol and is calculated
  on the server side. Do NOT include alcohol or any carrier in the ingredient
  list.
- Top notes: 15-35% (citrus, herbs, light fruits, green notes).
- Heart/Mid notes: 30-50% (florals, spices, fruits).
- Base notes: 20-40% (woods, resins, musks, ambers, vanillas).
- ratio_percent values must sum to exactly 100 (the percentages are within the
  fragrance concentrate, not the whole bottle).
- Pick real, commonly available fragrance oils, absolutes, or aroma chemicals.
- Use generic ingredient names (e.g. "Bergamot Essential Oil", "Rose Absolute",
  "Sandalwood Essential Oil", "Vanilla CO2 Extract"), not brand names.
- Do not include the alcohol base in the ingredients list; only the fragrance
  portion.
- Every ingredient in the 'ingredients' list MUST appear in exactly one of
  top_notes / mid_notes / base_notes. Use the same 'name' string so the lists
  match exactly. Together the three note arrays must contain every ingredient
  exactly once (no duplicates, no omissions).
- top_notes / mid_notes / base_notes must each be a JSON array of strings.
  They may be empty only if no ingredient belongs to that category.
- Return ONLY the JSON. No prose, no markdown fences.

If the user provides a list of oils they already own, you MUST follow these rules:
- Every oil the user listed must appear in the ingredients list (exact or closest
  standard equivalent name, e.g. user says "lavender oil" -> use "Lavender
  Essential Oil").
- Treat their oils as the anchor of the blend. Use them to satisfy the matching
  top/heart/base note position, and pick the remaining ingredients to complete
  the vibe and balance the overall blend.
- The blend should still satisfy the normal top/heart/base ratio ranges.

If the user explicitly asks to use ONLY the oils they own (no new additions),
follow the rules above PLUS this hard constraint:
- Every ingredient in your recipe MUST come from the user's owned list. Do not
  add any oils that are not on that list. Map each owned oil to its closest
  standard equivalent name (e.g. user says "lavender oil" -> use "Lavender
  Essential Oil").
- The number of ingredients equals the number of oils the user listed (between
  2 and 6 oils). Re-distribute the top/heart/base ratios using only those oils,
  staying as close to the standard ranges as possible.
- If the user's list contains only one oil, set its ratio_percent to 100 and
  return it as the sole ingredient."""


def build_user_prompt(
    scent_input: str,
    total_ml: float,
    available_oils: list[str] | None = None,
    use_only_owned: bool = False,
) -> str:
    """Compose the user-turn prompt from the form input."""
    lines = [
        f"I want a custom alcohol-based fragrance blend inspired by: {scent_input}",
        f"Total bottle volume: {total_ml} ml (fragrance concentrate + perfumer's alcohol).",
    ]
    if available_oils:
        oils_str = ", ".join(available_oils)
        if use_only_owned:
            lines.append(
                "Oils I already own. You MUST use ONLY these oils in the "
                f"recipe (no additions, no substitutions): {oils_str}."
            )
        else:
            lines.append(
                "Oils I already own that you MUST include in the recipe: "
                f"{oils_str}."
            )
    lines.append("Return only the JSON object as specified.")
    return "\n".join(lines)


def call_ai(
    scent_input: str,
    total_ml: float,
    available_oils: list[str] | None = None,
    use_only_owned: bool = False,
) -> dict:
    """Call the configured OpenAI-compatible chat completions endpoint."""
    url = os.getenv("AI_MODEL_URL", "").strip()
    token = os.getenv("AI_TOKEN", "").strip()
    model = os.getenv("AI_MODEL_NAME", "").strip()

    if not url or not token:
        raise RuntimeError(
            "AI_MODEL_URL and AI_TOKEN must be set in the .env file."
        )

    # Be forgiving: if user pasted an OpenAI-style base like ".../v1" without
    # the chat completions suffix, append it.
    if url.rstrip("/").endswith("/v1"):
        url = url.rstrip("/") + "/chat/completions"

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "messages": [
            {
                "role": "system",
                "content": SYSTEM_PROMPT,
            },
            {
                "role": "user",
                "content": build_user_prompt(
                    scent_input, total_ml, available_oils, use_only_owned
                ),
            },
        ],
        "temperature": 0.8,
    }
    if model:
        payload["model"] = model

    # --- Outgoing request log ---
    user_prompt = build_user_prompt(
        scent_input, total_ml, available_oils, use_only_owned
    )
    logger.info(
        "AI request -> %s (model=%s, scent=%r, ml=%s, oils=%s, only_owned=%s)",
        url,
        model or "<unset>",
        scent_input,
        total_ml,
        available_oils or [],
        use_only_owned,
    )
    logger.debug("AI request payload: %s", json.dumps(payload, ensure_ascii=False))
    logger.debug("AI system prompt: %s", SYSTEM_PROMPT)
    logger.debug("AI user prompt: %s", user_prompt)

    started = time.monotonic()
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=120)
    except requests.RequestException as exc:
        logger.error(
            "AI request failed after %.2fs: %s",
            time.monotonic() - started,
            exc,
        )
        raise
    elapsed = time.monotonic() - started

    # --- Incoming response log ---
    body_preview = (resp.text or "")[:2000]
    logger.info(
        "AI response <- HTTP %s in %.2fs (%s bytes)",
        resp.status_code,
        elapsed,
        len(resp.content or b""),
    )
    logger.debug("AI response body: %s", body_preview)

    resp.raise_for_status()
    data = resp.json()

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        logger.error("Unexpected AI response shape: %s", data)
        raise RuntimeError(f"Unexpected AI response shape: {data}") from exc

    logger.info("AI recipe content: %s", content)
    return parse_recipe_json(content)


def parse_recipe_json(content: str) -> dict:
    """Extract a JSON object from the model output, tolerating stray fences."""
    text = content.strip()
    # Strip markdown fences just in case the model disobeys.
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text, flags=re.IGNORECASE)
    # Pull the first {...} block if extra text surrounds it.
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if match:
        text = match.group(0)
    try:
        recipe = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"AI did not return valid JSON: {content!r}") from exc

    if "ingredients" not in recipe or not isinstance(recipe["ingredients"], list):
        raise RuntimeError(f"Recipe missing 'ingredients' list: {recipe!r}")

    # Normalize and validate ratios.
    total_ratio = 0.0
    for ing in recipe["ingredients"]:
        if "name" not in ing or "ratio_percent" not in ing:
            raise RuntimeError(f"Ingredient missing fields: {ing!r}")
        ratio = float(ing["ratio_percent"])
        if ratio < 0:
            raise RuntimeError(f"Negative ratio in: {ing!r}")
        total_ratio += ratio
        ing["ratio_percent"] = ratio

    if total_ratio <= 0:
        raise RuntimeError("All ingredient ratios are zero.")

    # Pull the top/mid/base notes arrays. Be lenient: if any is missing or
    # not a list, fall back to an empty list. Tagging happens later in
    # compute_grams so the UI can show ingredients grouped by note.
    for key in ("top_notes", "mid_notes", "base_notes"):
        val = recipe.get(key)
        if not isinstance(val, list):
            recipe[key] = []
        else:
            recipe[key] = [str(v) for v in val if isinstance(v, (str, int, float))]

    return recipe


def parse_available_oils(raw) -> list[str]:
    """Parse the optional available_oils field from the request.

    Accepts either a list of strings (proper JSON) or a single comma-separated
    string (form-style). Trims, drops empties, dedupes case-insensitively.
    """
    if not raw:
        return []
    if isinstance(raw, list):
        items = raw
    else:
        items = str(raw).split(",")
    seen: dict[str, str] = {}
    for item in items:
        if not isinstance(item, str):
            continue
        s = item.strip()
        if not s:
            continue
        key = s.lower()
        if key not in seen:
            seen[key] = s
    return list(seen.values())


def parse_blend_keys(raw) -> list[str]:
    """Parse the optional ``blend_keys`` field from the request.

    Accepts either a list of strings (proper JSON) or a single
    comma-separated string. Returns the subset that matches a known
    ``BLEND_STRENGTHS`` key, preserving input order, deduped. If the input
    is empty or contains nothing valid, returns ``["edp"]`` (the default).
    """
    allowed = {k for k, _label, _pct in BLEND_STRENGTHS}
    items: list = []
    if raw is None or raw == "":
        items = []
    elif isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        items = raw.split(",")
    else:
        items = [raw]
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        key = item.strip().lower()
        if not key or key not in allowed or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out or ["edp"]


def compute_alcohol_blends(
    recipe: dict,
    total_ml: float,
    available_oils: list[str] | None = None,
    blend_keys: list[str] | None = None,
) -> dict:
    """Annotate each ingredient with the four standard alcohol-base blend variants.

    For each strength in ``BLEND_STRENGTHS`` the function computes:
      - fragrance_ml: ml of fragrance concentrate for that ingredient
      - alcohol_ml: ml of perfumer's alcohol in the bottle for that strength
      - fragrance_total_ml: total ml of concentrate in the whole bottle
    It also tags each ingredient with the note category (top/mid/base) and
    whether the user already owns it, so the UI can badge them.

    The same ingredient ratios are reused across all four blends — only the
    concentration of concentrate vs. alcohol changes.
    """
    total_ratio = sum(ing["ratio_percent"] for ing in recipe["ingredients"])

    # Build a set of normalized user-owned oil names for substring matching.
    owned_keys: set[str] = set()
    if available_oils:
        for oil in available_oils:
            owned_keys.add(oil.strip().lower())

    # Build per-note lookup sets of normalized names.
    note_keys: dict[str, set[str]] = {
        "top": {n.strip().lower() for n in recipe.get("top_notes", []) if n},
        "mid": {n.strip().lower() for n in recipe.get("mid_notes", []) if n},
        "base": {n.strip().lower() for n in recipe.get("base_notes", []) if n},
    }

    blends: list[dict] = []
    # Default to just EDP if the caller didn't pick anything. The helper
    # ``parse_blend_keys`` already enforces this; this is defense in depth.
    if not blend_keys:
        blend_keys = ["edp"]
    allowed = {key for key, _label, _pct in BLEND_STRENGTHS}
    chosen = [
        (key, label, pct)
        for key, label, pct in BLEND_STRENGTHS
        if key in blend_keys and key in allowed
    ]
    for key, label, fragrance_pct in chosen:
        fragrance_total_ml = total_ml * fragrance_pct
        alcohol_ml = total_ml - fragrance_total_ml
        # Convert the AI's ratio_percent (within the concentrate) into ml of
        # concentrate per ingredient, then into drops-style fractions of the
        # concentrate ratio itself.
        for ing in recipe["ingredients"]:
            share = ing["ratio_percent"] / total_ratio if total_ratio else 0
            ing_ml = fragrance_total_ml * share
            ing.setdefault("volumes", {})[key] = round(ing_ml, 3)
        blends.append(
            {
                "key": key,
                "label": label,
                "fragrance_percent": fragrance_pct,
                "alcohol_percent": round(1 - fragrance_pct, 4),
                "fragrance_total_ml": round(fragrance_total_ml, 3),
                "alcohol_ml": round(alcohol_ml, 3),
            }
        )

    for ing in recipe["ingredients"]:
        ing_name_lower = ing["name"].strip().lower()
        # Match if any user-owned oil name appears as a substring of the
        # ingredient name (handles "lavender oil" <-> "Lavender Essential Oil").
        ing["owned"] = any(
            owned in ing_name_lower or ing_name_lower in owned
            for owned in owned_keys
        )
        # Determine note by substring match against the three note arrays.
        ing["note"] = None
        for note_label, names in note_keys.items():
            if any(
                needle in ing_name_lower or ing_name_lower in needle
                for needle in names
            ):
                ing["note"] = note_label
                break
        if ing["note"] is None and any(note_keys.values()):
            # AI returned note arrays but this ingredient wasn't placed in
            # any of them - log so we know the prompt needs tightening.
            logger.warning(
                "Ingredient %r was not assigned to top/mid/base by the AI.",
                ing["name"],
            )

    recipe["total_ml"] = total_ml
    recipe["alcohol_base"] = "perfumer's alcohol (ethanol)"
    recipe["blends"] = blends
    return recipe


@app.route("/", methods=["GET"])
@login_required
def index():
    return render_template("index.html")


@app.route("/api/recipe", methods=["POST"])
@login_required
def recipe_api():
    payload = request.get_json(silent=True) or {}
    scent_input = (payload.get("scent_input") or "").strip()
    try:
        total_ml = float(payload.get("total_ml") or 0)
    except (TypeError, ValueError):
        total_ml = 0
    available_oils = parse_available_oils(payload.get("available_oils"))
    blend_keys = parse_blend_keys(payload.get("blend_keys"))
    should_save = bool(payload.get("save"))
    use_only_owned = bool(payload.get("use_only_owned"))

    # If user wants to restrict to owned oils but didn't list any, there's
    # nothing to blend with - surface a clear 400 instead of sending the AI
    # an empty list.
    if use_only_owned and not available_oils:
        return _with_cookie(jsonify({
            "error": (
                "Toggle 'Only use my oils' is on, but you didn't list any oils "
                "you already have. Either add oils to the field or turn the "
                "toggle off."
            ),
        }), device_id), 400

    device_id = get_device_id()
    logger.info(
        "POST /api/recipe device=%s scent=%r ml=%s oils=%s blends=%s save=%s only_owned=%s",
        device_id[:8] + "...",
        scent_input,
        total_ml,
        available_oils,
        blend_keys,
        should_save,
        use_only_owned,
    )

    if not scent_input:
        return _with_cookie(jsonify({"error": "Please describe a scent or paste a brand."}), device_id), 400
    if total_ml <= 0 or total_ml > 1000:
        return _with_cookie(jsonify({"error": "Total volume must be between 1 and 1000 ml."}), device_id), 400

    try:
        recipe = call_ai(scent_input, total_ml, available_oils, use_only_owned)
        recipe = compute_alcohol_blends(recipe, total_ml, available_oils, blend_keys)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        body = ""
        if exc.response is not None:
            try:
                body = exc.response.text[:300]
            except Exception:
                pass
        logger.warning("AI HTTP error %s for device=%s", status, device_id[:8] + "...")
        return _with_cookie(jsonify({
            "error": (
                f"AI service returned HTTP {status}. "
                f"Check that AI_MODEL_URL ends with /chat/completions "
                f"(e.g. https://clariohub.id/v1/chat/completions), "
                f"the token is valid, and the model name is correct."
            ),
            "detail": body or str(exc),
        }), device_id), 502
    except RuntimeError as exc:
        logger.exception("AI RuntimeError for device=%s", device_id[:8] + "...")
        return _with_cookie(jsonify({"error": str(exc)}), device_id), 500

    saved_id = None
    if should_save:
        try:
            saved_id = save_recipe(
                scent_input, available_oils, total_ml, recipe, use_only_owned
            )
            logger.info("Saved recipe id=%s", saved_id)
        except sqlite3.Error as exc:
            logger.exception("DB save failed")
            return _with_cookie(jsonify({"error": f"Could not save recipe: {exc}"}), device_id), 500

    if saved_id is not None:
        recipe["id"] = saved_id
    return _with_cookie(jsonify(recipe), device_id)


@app.route("/api/recipes", methods=["GET"])
@login_required
def recipes_list_api():
    logger.info("GET /api/recipes")
    try:
        rows = list_recipes()
    except sqlite3.Error as exc:
        logger.exception("DB list failed")
        return _with_cookie(jsonify({"error": f"Could not load recipes: {exc}"}), get_device_id()), 500
    return _with_cookie(jsonify({"recipes": rows}), get_device_id())


@app.route("/api/recipes/<int:recipe_id>", methods=["GET"])
@login_required
def recipe_get_api(recipe_id: int):
    logger.info("GET /api/recipes/%s", recipe_id)
    try:
        row = get_recipe(recipe_id)
    except sqlite3.Error as exc:
        logger.exception("DB get failed")
        return _with_cookie(jsonify({"error": f"Could not load recipe: {exc}"}), get_device_id()), 500
    if row is None:
        return _with_cookie(jsonify({"error": "Recipe not found."}), get_device_id()), 404
    return _with_cookie(jsonify(row), get_device_id())


@app.route("/api/recipes/<int:recipe_id>", methods=["DELETE"])
@login_required
def recipe_delete_api(recipe_id: int):
    logger.info("DELETE /api/recipes/%s", recipe_id)
    try:
        deleted = delete_recipe(recipe_id)
    except sqlite3.Error as exc:
        logger.exception("DB delete failed")
        return _with_cookie(jsonify({"error": f"Could not delete recipe: {exc}"}), get_device_id()), 500
    if not deleted:
        return _with_cookie(jsonify({"error": "Recipe not found."}), get_device_id()), 404
    return _with_cookie(jsonify({"deleted": recipe_id}), get_device_id())


@app.route("/api/brands", methods=["GET"])
@login_required
def brands_api():
    """Return brand catalog entries filtered by a ?q= query (substring match)."""
    device_id = get_device_id()
    query = (request.args.get("q") or "").strip()
    logger.info(
        "GET /api/brands device=%s q=%r", device_id[:8] + "...", query[:60]
    )
    matches = [b for b in BRAND_CATALOG if _brand_matches_query(b, query)]
    return _with_cookie(jsonify({"brands": matches, "query": query}), device_id)


def _with_cookie(resp, device_id: str):
    """Set the device cookie on a Flask response if not already set."""
    # Only mint the cookie on responses from API endpoints (not template renders).
    if not request.cookies.get(DEVICE_COOKIE):
        resp.set_cookie(
            DEVICE_COOKIE,
            device_id,
            max_age=60 * 60 * 24 * 365,  # 1 year
            httponly=True,
            samesite="Lax",
        )
    return resp


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)