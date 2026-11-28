"""Client for a local OpenAI-compatible chat endpoint (vLLM, Ollama /v1). stdlib only.

Data must not leave the environment: the client refuses any host that does not resolve to a
loopback, private or link-local address, unless the host is listed in llm.allow_hosts.
Requests ask for JSON-schema constrained output (falling back to plain JSON mode for servers
that do not support schemas); the reply is parsed strictly and any failure raises LlmError,
which the pipeline turns into "held".
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse

from vmtool.config import LlmConfig


class LlmError(Exception):
    pass


def _local_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as e:
        raise LlmError(f"cannot resolve LLM host {host!r}: {e}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not (ip.is_loopback or ip.is_private or ip.is_link_local):
            return False
    return True


class LlmClient:
    def __init__(self, cfg: LlmConfig):
        self.cfg = cfg
        self.model = cfg.model
        self._checked = False

    def _check_host(self) -> None:
        if self._checked:
            return
        u = urlparse(self.cfg.base_url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise LlmError(f"bad llm.base_url: {self.cfg.base_url!r}")
        if u.hostname not in self.cfg.allow_hosts and not _local_host(u.hostname):
            raise LlmError(f"refusing LLM host {u.hostname!r}: not a local/private address (see llm.allow_hosts)")
        self._checked = True

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        url = self.cfg.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
        # Never use a proxy from the environment: the endpoint is local by design.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=self.cfg.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def complete_json(self, messages: list[dict[str, str]], schema: dict[str, Any], name: str) -> dict[str, Any]:
        self._check_host()
        base = {"model": self.model, "messages": messages, "temperature": 0, "max_tokens": 400}
        attempts = [
            {**base, "response_format": {"type": "json_schema",
                                          "json_schema": {"name": name, "schema": schema, "strict": True}}},
            {**base, "response_format": {"type": "json_object"}},
        ]
        last: Exception | None = None
        for body in attempts:
            try:
                data = self._post(body)
                content = data["choices"][0]["message"]["content"]
                return parse_json_reply(content)
            except urllib.error.HTTPError as e:
                last = e
                if e.code in (400, 422):  # schema mode not supported: try plain JSON mode
                    continue
                raise LlmError(f"LLM HTTP {e.code}") from e
            except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as e:
                raise LlmError(f"LLM unreachable: {getattr(e, 'reason', e)}") from e
            except (KeyError, IndexError, TypeError, ValueError) as e:
                raise LlmError(f"LLM reply not usable: {e}") from e
        raise LlmError(f"LLM rejected both request formats: {last}")


def parse_json_reply(content: Any) -> dict[str, Any]:
    if isinstance(content, dict):
        return content
    text = str(content).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()  # reasoning models
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("reply is not a JSON object")
    return obj
