"""Shared Gemini API client with retries and structured JSON output parsing."""

from __future__ import annotations

import json
import time
from typing import Any

import structlog
from google import genai
from google.genai import types

logger = structlog.get_logger()

_client: genai.Client | None = None


def get_client(api_key: str) -> genai.Client:
    global _client
    if _client is None:
        _client = genai.Client(api_key=api_key)
    return _client


def generate_json(
    api_key: str,
    model: str,
    system_instruction: str,
    user_prompt: str,
    temperature: float = 0.7,
    max_output_tokens: int = 4000,
    max_retries: int = 3,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Call Gemini and parse the response as JSON. Retries on failure."""
    client = get_client(api_key)

    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(
                model=model,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                    response_mime_type="application/json",
                ),
            )

            raw_text = response.text
            if not raw_text:
                raise ValueError("Empty response from Gemini")

            parsed = json.loads(raw_text)
            logger.info(
                "gemini_call_success",
                model=model,
                attempt=attempt + 1,
                response_length=len(raw_text),
            )
            return parsed

        except json.JSONDecodeError as e:
            logger.warning(
                "gemini_json_parse_error",
                attempt=attempt + 1,
                error=str(e),
                raw_text=raw_text[:500] if raw_text else "empty",
            )
            if attempt < max_retries - 1:
                user_prompt += (
                    "\n\nIMPORTANT: Your previous response was not valid JSON. "
                    "You MUST respond with valid JSON only, no markdown fences or extra text."
                )
                time.sleep(2 ** attempt)
            else:
                raise

        except Exception as e:
            logger.warning(
                "gemini_api_error",
                attempt=attempt + 1,
                error=str(e),
                error_type=type(e).__name__,
            )
            if attempt < max_retries - 1:
                time.sleep(2 ** attempt)
            else:
                raise
