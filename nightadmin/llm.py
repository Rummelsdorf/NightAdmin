"""Minimal Ollama client.

Only the small subset NightAdmin needs: availability probing and a blocking
chat call that can be constrained to emit parseable JSON. No SDK dependency.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


class LLMError(RuntimeError):
    """Ollama is unreachable, timed out, or returned an unusable answer."""


@dataclass
class ChatOptions:
    temperature: float = 0.2
    num_ctx: int = 4096
    num_predict: int = 512
    json_mode: bool = False
    think: bool = False


class Ollama:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "qwen3.5:2b",
        timeout: float = 300.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    # -- plumbing --------------------------------------------------------------

    def _post(self, path: str, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:500]
            raise LLMError(f"Ollama HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise LLMError(f"cannot reach Ollama at {self.base_url}: {exc.reason}") from exc
        except TimeoutError as exc:
            raise LLMError(f"Ollama timed out after {self.timeout:.0f}s") from exc
        except json.JSONDecodeError as exc:
            raise LLMError(f"Ollama returned invalid JSON: {exc}") from exc

    def _get(self, path: str, timeout: float = 5.0) -> dict[str, Any]:
        try:
            with urllib.request.urlopen(f"{self.base_url}{path}", timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - probe should never raise
            raise LLMError(str(exc)) from exc

    # -- public API ------------------------------------------------------------

    def installed_models(self) -> list[str]:
        payload = self._get("/api/tags")
        return [m.get("name", "") for m in payload.get("models", [])]

    def available(self) -> tuple[bool, str]:
        """Return (ok, human readable detail) without raising."""
        try:
            models = self.installed_models()
        except LLMError as exc:
            return False, str(exc)
        if self.model not in models:
            wanted = self.model.split(":", 1)[0]
            near = [m for m in models if m.split(":", 1)[0] == wanted]
            hint = f" (did you mean {', '.join(near)}?)" if near else ""
            return False, f"model {self.model!r} is not installed{hint}"
        return True, f"model {self.model} ready ({len(models)} installed)"

    def chat(self, system: str, user: str, options: ChatOptions | None = None) -> str:
        opts = options or ChatOptions()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "think": opts.think,
            "keep_alive": "10m",
            "options": {
                "temperature": opts.temperature,
                "num_ctx": opts.num_ctx,
                "num_predict": opts.num_predict,
            },
        }
        if opts.json_mode:
            payload["format"] = "json"
        result = self._post("/api/chat", payload)
        if result.get("error"):
            raise LLMError(str(result["error"]))
        content = (result.get("message") or {}).get("content", "")
        if not content.strip():
            raise LLMError("Ollama returned an empty response")
        return content

    def chat_json(self, system: str, user: str, options: ChatOptions | None = None) -> Any:
        opts = options or ChatOptions()
        opts.json_mode = True
        raw = self.chat(system, user, opts)
        return parse_json_response(raw)


def parse_json_response(raw: str) -> Any:
    """Parse JSON from a model answer, tolerating fences and prose around it."""
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Grab the first balanced JSON object/array inside chatter.
    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\[{]", text):
        try:
            value, _ = decoder.raw_decode(text[match.start() :])
            return value
        except json.JSONDecodeError:
            continue
    raise LLMError(f"could not parse JSON from model output: {text[:200]!r}")
