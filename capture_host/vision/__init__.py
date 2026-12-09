"""Pluggable vision results readers."""

from .base import (ResultsReader, PlayerResult, RaceReadResult, VisionError,
                   build_prompt, parse_model_json)

__all__ = ["ResultsReader", "PlayerResult", "RaceReadResult", "VisionError",
           "build_prompt", "parse_model_json", "make_reader"]


def make_reader(config, players=None):
    """Build a ResultsReader from the model section of the config.
    `players` (session player numbers) lets the colour reader ignore
    colours nobody in the session has."""
    model = config.get("model", {})
    backend = model.get("backend", "color")
    if backend == "color":
        from .color_reader import ColorReader
        color = model.get("color", {})
        return ColorReader(hues=color.get("hues"), players=players)
    if backend == "groq":
        from .groq_reader import GroqReader
        groq = model.get("groq", {})
        return GroqReader(api_key=groq["api_key"],
                          model=groq.get(
                              "model",
                              "meta-llama/llama-4-scout-17b-16e-instruct"))
    if backend == "gemini":
        from .gemini_reader import GeminiReader
        gemini = model.get("gemini", {})
        return GeminiReader(api_key=gemini["api_key"],
                            model=gemini.get("model", "gemini-2.0-flash"))
    raise VisionError(f"unknown model backend: {backend}")
