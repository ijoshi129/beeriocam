"""Read a results screen with the Google Gemini API (free tier)."""

from .base import (ResultsReader, VisionError, build_prompt, parse_model_json,
                   prepare_jpeg)


class GeminiReader(ResultsReader):
    """Sends a frame to Gemini and parses the structured result."""

    def __init__(self, api_key, model="gemini-2.0-flash"):
        try:
            from google import genai
        except ImportError as exc:
            raise VisionError(
                "google-genai is not installed. Activate the venv and run:\n"
                "    pip install -r requirements.txt"
            ) from exc
        self._genai = genai
        self._client = genai.Client(api_key=api_key)
        self._model = model

    def read_results(self, frame):
        jpeg = prepare_jpeg(frame)

        from google.genai import types
        prompt = build_prompt()
        try:
            response = self._client.models.generate_content(
                model=self._model,
                contents=[
                    prompt,
                    types.Part.from_bytes(data=jpeg,
                                          mime_type="image/jpeg"),
                ],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json"),
            )
        except Exception as exc:  # SDK raises a variety of error types
            raise VisionError(f"Gemini request failed: {exc}") from exc

        return parse_model_json(response.text or "")
