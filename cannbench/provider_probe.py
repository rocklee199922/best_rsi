"""Check a DeepSeek Harness provider with its configured model and tool interface."""

import json
import os
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe(provider, model):
    root = Path.home() / ".dsh"
    lines = (root / "profiles/desktop/cordis.patch.yml").read_text(encoding="utf-8-sig").splitlines()
    start = lines.index("      " + provider + ":") + 1
    settings = {}
    for line in lines[start:]:
        if line.strip() and len(line) - len(line.lstrip()) <= 6:
            break
        key, _, value = line.partition(":")
        if key in ("        baseURL", "        apiKeyEnv", "        api"):
            settings[key.strip()] = value.strip().strip("\"'")
    base = settings["baseURL"].rstrip("/")
    ref = settings["apiKeyEnv"]
    if urllib.parse.urlsplit(base).scheme != "https" or settings["api"] != "openai-completions":
        return False, "Unsupported provider transport"
    token = os.environ.get(ref)
    if not token:
        for line in (root / ".credentials.yaml").read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.strip().partition(":")
            if key == ref:
                token = value.strip().strip("\"'")
                break
    if not token:
        return False, "Credential unavailable"
    function = {"name": "check", "description": "Confirm availability", "parameters": {
        "type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}}
    body = {"model": model, "messages": [{"role": "user", "content": "Call check with ok true."}],
            "tools": [{"type": "function", "function": function}], "max_tokens": 128, "stream": False}
    request = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=20) as response:
            choice = json.load(response)["choices"][0]
        for call in choice["message"].get("tool_calls") or []:
            fn = call["function"]
            if fn["name"] == "check" and json.loads(fn["arguments"]) == {"ok": True}:
                return True, "Tool call confirmed"
        return False, "Expected tool call missing"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
