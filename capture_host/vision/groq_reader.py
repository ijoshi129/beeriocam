"""Read a results screen with the Groq API (free tier).

Groq exposes a standard chat completions endpoint, so this talks to it
directly with `requests`, no extra SDK needed.
"""

import base64

import requests

from .base import (ResultsReader, VisionError, build_prompt, parse_model_json,
                   prepare_jpeg)

_GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


class GroqReader(ResultsReader):
    """Sends a frame to a Groq vision model and parses the result."""

    def __init__(self, api_key,
                 model="meta-llama/llama-4-scout-17b-16e-instruct",
                 timeout=45):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def read_results(self, frame):
        b64 = base64.b64encode(prepare_jpeg(frame)).decode("ascii")

        payload = {
            "model": self.model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": build_prompt()},
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }
        try:
            resp = requests.post(
                _GROQ_URL,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=payload, timeout=self.timeout)
        except requests.RequestException as exc:
            raise VisionError(f"Groq request failed: {exc}") from exc

        if resp.status_code >= 400:
            detail = resp.text
            try:
                detail = resp.json().get("error", {}).get("message", detail)
            except ValueError:
                pass
            raise VisionError(f"Groq HTTP {resp.status_code}: {detail}")

        try:
            text = resp.json()["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise VisionError(f"unexpected Groq response: {exc}") from exc

        return parse_model_json(text or "")
