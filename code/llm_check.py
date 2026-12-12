"""Smoke test for Gemini access.

Loads GEMINI_API_KEY from the repo-root .env, lists the "flash" models the key
can use, sends one short prompt to the newest one, and prints the model name,
reply and token usage. The API key is never printed.

Usage (from the repo root):  python code/llm_check.py
"""

import os
import re
import sys
from pathlib import Path

from dotenv import load_dotenv
from google import genai

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_PROMPT = "Reply with the word OK"
# Specialised variants that do not answer a plain text prompt.
SKIP_WORDS = ("tts", "image", "audio", "live", "embedding")


def version_key(name: str) -> tuple:
    """Sort key: higher version first, then stable over preview/exp, then full over lite."""
    match = re.search(r"gemini-(\d+(?:\.\d+)*)", name)
    version = tuple(int(p) for p in match.group(1).split(".")) if match else (0,)
    stable = not any(w in name for w in ("preview", "exp"))
    full = "lite" not in name
    return (version, stable, full)


def main() -> int:
    load_dotenv(REPO_ROOT / ".env")
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key or api_key == "your-key-here":
        print(f"GEMINI_API_KEY is not set. Copy code/.env.example to {REPO_ROOT / '.env'} and fill it in.")
        return 1

    client = genai.Client(api_key=api_key)

    flash = []
    for model in client.models.list():
        name = model.name or ""
        actions = model.supported_actions or []
        if "flash" in name and "generateContent" in actions:
            flash.append(name)

    if not flash:
        print("No flash models with generateContent are available to this key.")
        return 1

    flash.sort(key=version_key, reverse=True)
    print(f"Flash models available ({len(flash)}):")
    for name in flash:
        print(f"  {name}")

    text_models = [n for n in flash if not any(w in n for w in SKIP_WORDS)]
    chosen = (text_models or flash)[0]

    response = client.models.generate_content(model=chosen, contents=TEST_PROMPT)
    usage = response.usage_metadata

    print()
    print(f"Model:  {chosen}")
    print(f"Reply:  {(response.text or '').strip()}")
    if usage:
        print(
            "Tokens: "
            f"prompt={usage.prompt_token_count} "
            f"output={usage.candidates_token_count} "
            f"thinking={getattr(usage, 'thoughts_token_count', None) or 0} "
            f"total={usage.total_token_count}"
        )
    else:
        print("Tokens: usage metadata not returned")
    return 0


if __name__ == "__main__":
    sys.exit(main())
