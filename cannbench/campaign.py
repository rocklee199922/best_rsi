"""Continue a configured CANNBench campaign and keep its original DeepSeek sessions."""

import argparse
from contextlib import nullcontext
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from cannbench.live_scores import ScoreReader
from cannbench.focus import active_focus
from harness.model_policy import unsuccessful_streak
from harness.runtime import nonempty_text, positive_int, read_json, run_lock, write_json

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "cannbench/runs"
TERMINAL = {"passed", "exhausted"}
HARD_FAILURE = re.compile(
    r"\b401\b|\b402\b|invalid[_ -]?(?:api[_ -]?)?key|invalid[_ -]?(?:token|credential)|"
    r"api[_ -]?key.{0,28}(?:invalid|expired|revoked)|unauthori[sz]ed|"
    r"authentication[_ -]?(?:failed|error|required)|permission_denied|"
    r"forbidden.{0,32}(?:api|auth|key)|(?:api|auth|key).{0,32}\b403\b|"
    r"billing|insufficient[_ -]?(?:quota|balance)|(?:model|deployment)[_ -]?not[_ -]?found|"
    r"密钥(?:无效|过期)|鉴权失败|余额不足", re.IGNORECASE)
RETRY_FAILURE = re.compile(
    r"\b429\b|\b50[0-4]\b|transport|rate[_ -]?limit|overloaded|timed?[_ -]?out|"
    r"econnreset|econnrefused|network[_ -]?error|service[_ -]?unavailable", re.IGNORECASE)

# MCP strips failure details from llm/retry summaries. Read just the session's
# provider events from the desktop archive without printing error messages.
EVENT_READER = r"""
const fs = require('node:fs');
const zlib = require('node:zlib');
const file = process.argv[1];
const cursor = Number(process.argv[2]);
const all = zlib.zstdDecompressSync(fs.readFileSync(file)).toString('utf8');
const selected = [];
let scanned = cursor;
let pollingInbox = false;
for (const line of all.split(/\r?\n/)) {
  if (!line) continue;
  let e;
  try { e = JSON.parse(line); } catch { continue; }
  if (!Number.isInteger(e.seq) || e.seq <= cursor) continue;
  scanned = Math.max(scanned, e.seq);
  const d = e.data || {};
  if (['turn/start', 'turn/end', 'user/message', 'tool/call'].includes(e.type)) {
    pollingInbox = false;
    if (e.type === 'tool/call' && d.name === 'pwsh') {
      try {
        const cmd = JSON.parse(d.arguments).command || '';
        pollingInbox = /Start-Sleep/i.test(cmd) && /handoff[\\/]inbox\b/i.test(cmd)
          && !/Set-Content|Out-File|WriteAll|Remove-Item|Start-Process/i.test(cmd);
      } catch {}
    }
  }
  if (e.type === 'model/selection') {
    selected.push({seq:e.seq, type:'provider-selection', provider:d.provider});
  } else if (e.type === 'assistant/message' || e.type === 'tool/call') {
    selected.push({seq:e.seq, type:'provider-progress'});
  } else if (e.type === 'llm/retry' || /^(llm|provider|model)\/(error|failed|failure)$/.test(e.type)) {
    const f = d.failure || d.error || d;
    selected.push({seq:e.seq, type:e.type, provider:d.provider,
      retry:d.retry, code:f.code || f.status, message:f.message || (typeof f === 'string' ? f : '')});
  } else if (e.type === 'turn/end' && d.reason && d.reason !== 'completed') {
    const reason = d.reason;
    selected.push({seq:e.seq, type:e.type, provider:d.provider,
      code:reason.code || reason.status || reason.kind,
      message:reason.message || reason.error?.message || (typeof reason === 'string' ? reason : '')});
  }
}
process.stdout.write(JSON.stringify({scanned, events:selected.slice(-500), pollingInbox}));
"""


class Bridge:
    def __init__(self):
        settings = read_json(Path.home() / ".dsh/mcp-bridge.json")
        url = urlsplit(settings["url"])
        if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1", "localhost")
                or url.path != "/mcp" or not settings.get("running")):
            raise ValueError("DeepSeek MCP bridge is not running on loopback")
        self.host, self.port = url.hostname, url.port
        self.session = None
        self.protocol = None
        self.counter = 0
        self.token = settings["token"]
        result = self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                         "clientInfo": {"name": "RSI CANNBench", "version": "1"}})
        self.protocol = result["protocolVersion"]
        self.rpc("notifications/initialized", {}, notify=True)

    def rpc(self, method, params, *, notify=False):
        self.counter += 1
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            payload["id"] = self.counter
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.protocol:
            headers["MCP-Protocol-Version"] = self.protocol
        # The host can take up to 30 seconds to admit a prompt before its wait starts.
        wait_ms = params.get("arguments", {}).get("timeoutMs", 0)
        timeout = max(45, wait_ms / 1000 + 30)
        connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            connection.request("POST", "/mcp", json.dumps(payload, ensure_ascii=True), headers=headers)
            response = connection.getresponse()
            if response.status >= 400:
                raise OSError(f"{method}: bridge HTTP {response.status}")
            self.session = response.getheader("Mcp-Session-Id") or self.session
            content_type = response.getheader("Content-Type", "")
            body = response.read().decode("utf-8")
        finally:
            connection.close()
        if notify:
            return None
        if "text/event-stream" in content_type:
            rows = [json.loads(line[5:]) for line in body.splitlines() if line.startswith("data:")]
            message = next((row for row in rows if row.get("id") == self.counter), {})
        else:
            message = json.loads(body)
        if "result" not in message:
            raise ValueError(f"{method}: MCP error {message.get('error', {}).get('code', 'missing result')}")
        return message["result"]

    def call(self, name, **args):
        result = self.rpc("tools/call", {"name": name, "arguments": args})
        if result.get("isError"):
            raise ValueError(f"DeepSeek MCP rejected {name}")
        data = result.get("structuredContent")
        if data is None:
            data = json.loads(next(x["text"] for x in result["content"] if x.get("type") == "text"))
        return data


def session_log(session, cursor):
    if not re.fullmatch(r"session-[0-9a-f-]{36}", session):
        raise ValueError("Invalid DeepSeek session ID")
    matches = list((Path.home() / ".dsh" / "sessions").glob("*/" + session + "/session.v4.jsonl.zstd"))
    if len(matches) != 1:
        return {"scanned": cursor, "events": []}
    file = matches[0]
    if not file.is_file():
        return {"scanned": cursor, "events": []}
    completed = subprocess.run(["node", "-e", EVENT_READER, str(file), str(cursor)],
                               capture_output=True, check=True, timeout=15)
    return json.loads(completed.stdout)


def provider_fault(events, provider):
    """Return a current credential error or a sequence of unresolved API retries."""
    last, retries, selected = None, 0, provider
    for event in events:
        if event["type"] == "provider-selection":
            selected = event.get("provider")
            last, retries = None, 0
            continue
        if event["type"] == "provider-progress" and selected == provider:
            last, retries = None, 0
            continue
        if (event.get("provider") or selected) != provider:
            continue
        text = f"{event.get('code') or ''} {event.get('message') or ''}"
        if HARD_FAILURE.search(text):
            last = (event["seq"], "credential, quota, or model endpoint rejected")
        elif RETRY_FAILURE.search(text):
            retries = max(retries + 1, event["retry"] if type(event.get("retry")) is int else 0)
            if retries >= 2 and last is None:
                last = (event["seq"], "unresolved repeated API transport or rate-limit error")
    return last


def archive_complete(run, target):
    for number in range(1, target + 1):
        path = run / "rounds" / f"{number:03d}" / "report.json"
        if not path.is_file() or read_json(path).get("round") != number:
            return False
    return True


def active_handoff(experiment):
    inbox = experiment / "handoff/inbox"
    for path in sorted(inbox.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        if (experiment / "handoff/answers" / path.name).is_file():
            continue
        task = read_json(path)
        if task.get("expires_at", 0) > time.time():
            return path.stem
    return None


def note(task, text):
    print(datetime.now(timezone.utc).isoformat(timespec="seconds"), task, text, flush=True)


class Campaign:
    def __init__(self, manifest):
        self.folder = manifest.parent
        self.plan = read_json(manifest)
        self.state_file = self.folder / "status.json"
        self.state = read_json(self.state_file) if self.state_file.is_file() else {}
        self.entries = self.state.setdefault("tasks", {})
        self.workers = {}
        self.focus_scores = ScoreReader() if self.plan.get("first_local_pass_only") else None
        self.providers = self.plan["providers"]
        self.model = self.plan["model"]
        self.model_policy = None
        if self.plan.get("model_policy"):
            self.model_policy = read_json(self.folder / self.plan["model_policy"])
            if (not nonempty_text(self.model_policy.get("high_model"))
                    or self.model_policy["high_model"] == self.model
                    or not positive_int(self.model_policy.get("after_unsuccessful_candidates"))):
                raise ValueError("Expected a distinct high_model and a positive candidate threshold")
            if self.model_policy.get("routing", "session") not in ("role", "session"):
                raise ValueError("Unknown model routing mode")
            if self.model_policy.get("routing") == "role" and not positive_int(self.model_policy.get("implementation_failures")):
                raise ValueError("Expected a positive implementation_failures threshold")
        self.bridge = None

    def save(self):
        write_json(self.state_file, self.state)

    def session(self, task):
        if self.bridge is None:
            self.bridge = Bridge()
        remote = self.bridge.call("dsh_get_session", sessionId=task["session"])
        return remote.get("session", remote)

    def scheduled_provider_ready(self, switch):
        if not switch.get("provider"):
            return True
        if switch["provider"] not in self.providers:
            raise ValueError("Scheduled provider is outside the authorized chain")
        key = [switch["effective_at"], switch["provider"], switch["model"]]
        check = self.state.get("scheduled_provider_probe", {})
        now = time.time()
        if check.get("route") == key and (check["ok"] or now < check["retry_at"]):
            return check["ok"]
        from cannbench.provider_probe import probe
        try:
            ok, reason = probe(switch["provider"], switch["model"])
        except (OSError, KeyError, ValueError, IndexError) as exc:
            ok, reason = False, type(exc).__name__
        self.state["scheduled_provider_probe"] = {"route": key, "ok": ok, "result": reason,
                                                 "checked_at": now, "retry_at": now + self.plan["api_interval_seconds"]}
        note("campaign", f"scheduled provider {switch['provider']} / {switch['model']}: {reason}")
        return ok

    def select_model(self, task, entry, remote, experiment):
        """Keep a confirmed escalation for this run, including after controller restarts."""
        route = remote["model"]
        if route["provider"] not in self.providers:
            raise ValueError("Session provider is outside the authorized chain")
        if not self.model_policy:
            return remote, self.model
        high = self.model_policy["high_model"]
        if self.model_policy.get("routing") == "role":
            config = {**self.model_policy, "low_model": self.model, "session": task["session"], "providers": self.providers}
            pinned = task.get("role_model")
            provider = task.get("role_provider")
            switch = self.plan.get("scheduled_role_model")
            scheduled = switch if switch and task["run"] in switch["runs"] else {}
            if route["model"] not in (self.model, high, pinned, scheduled.get("model")):
                raise ValueError("Session model is outside the configured role models")
            if (scheduled and datetime.now(timezone.utc) >= datetime.fromisoformat(switch["effective_at"])
                    and self.scheduled_provider_ready(switch)):
                pinned = switch["model"]
                provider = switch.get("provider", provider)
            if pinned:
                if provider and provider not in self.providers:
                    raise ValueError("Pinned provider is outside the authorized chain")
                config.update(low_model=pinned, high_model=pinned)
                selection = {"provider": provider, "model": pinned}
                move = provider and entry.get("applied_role_route") != selection
                destination = provider if move else route["provider"]
                busy = (remote["state"].get("running") or remote["state"].get("queue")
                        or remote.get("pendingInteractions"))
                if (route["model"] != pinned or route["provider"] != destination) and not busy:
                    self.bridge.call("dsh_configure_session", sessionId=task["session"],
                                     model={"provider": destination, "model": pinned})
                    remote = self.session(task)
                    route = remote["model"]
                    if (route["provider"], route["model"]) != (destination, pinned):
                        raise ValueError("DeepSeek did not confirm the pinned role route")
                if move:
                    if (route["provider"], route["model"]) == (provider, pinned):
                        entry["applied_role_route"] = selection
                    else:
                        config["target_provider"] = provider
            path = experiment / "handoff" / "model-routing.json"
            path.parent.mkdir(exist_ok=True)
            if not path.is_file() or read_json(path) != config:
                write_json(path, config)
            if entry.get("model") != route["model"] or entry.get("provider") != route["provider"]:
                entry.update(api_cursor=remote["state"]["cursor"], next_api_check=0)
                entry.pop("api_blocked", None)
            return remote, route["model"]
        threshold = self.model_policy["after_unsuccessful_candidates"]
        record = experiment / "model-escalation.json"
        if record.is_file():
            decision = read_json(record)
            high = decision["to_model"]
        else:
            if route["model"] != self.model:
                raise ValueError("Unexpected session model before escalation")
            run = experiment / "run"
            if not (run / "state.json").is_file():
                return remote, self.model
            state = read_json(run / "state.json")
            if state["phase"] == "done":
                return remote, self.model
            evidence = unsuccessful_streak(run, state, threshold)
            if not evidence:
                return remote, self.model
            decision = {"run_id": state["run_id"], "session": task["session"], "from_model": self.model,
                        "to_model": high, "threshold": threshold, "candidates": evidence,
                        "triggered_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            write_json(record, decision)
        if decision["session"] != task["session"] or route["model"] not in (self.model, high):
            raise ValueError("Session route differs from the recorded model escalation")
        if route["model"] != high:
            self.bridge.call("dsh_configure_session", sessionId=task["session"],
                             model={"provider": route["provider"], "model": high})
            remote = self.session(task)
        if remote["model"]["provider"] != route["provider"]:
            raise ValueError("DeepSeek changed the provider during model escalation")
        if remote["model"]["model"] != high:
            raise ValueError("DeepSeek did not confirm the model escalation")
        if "confirmed_at" not in decision:
            decision.update(provider=route["provider"], confirmed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            write_json(record, decision)
            note(task["name"], f"confirmed {self.model} -> {high} after {len(decision['candidates'])} candidates")
        if entry.get("model") != high:
            # Do not attribute failures of the old model to the new endpoint.
            entry.update(api_cursor=remote["state"]["cursor"], next_api_check=0)
            entry.pop("api_blocked", None)
        return remote, high

    def check_provider(self, task, entry, remote, expected_model):
        session, now = task["session"], time.time()
        model = remote["model"]
        provider = model["provider"]
        entry.update(provider=provider, model=model["model"])
        if model["model"] != expected_model or provider not in self.providers:
            raise ValueError("Session route is outside the authorized provider/model chain")
        if now < entry.get("next_api_check", 0):
            return
        if "api_cursor" not in entry:
            entry["api_cursor"] = max(0, remote["state"]["cursor"] - 120)
        raw = session_log(session, entry["api_cursor"])
        failure = provider_fault(raw["events"], provider)
        if failure:
            sequence, kind = failure
            index = self.providers.index(provider) + 1
            if index == len(self.providers):
                entry["api_blocked"] = kind
                note(task["name"], f"{provider}: {kind}; authorized providers exhausted")
            else:
                replacement = self.providers[index]
                self.bridge.call("dsh_configure_session", sessionId=session,
                                 model={"provider": replacement, "model": expected_model})
                confirmed = self.session(task)["model"]
                if (confirmed["provider"], confirmed["model"]) != (replacement, expected_model):
                    raise ValueError("DeepSeek did not confirm the provider switch")
                entry.update(provider=replacement, last_failover=now, wake_after_api_failure=True)
                entry.pop("api_blocked", None)
                note(task["name"], f"{provider} -> {replacement}, same model, {kind}, event {sequence}")
        elif any(event["type"] == "provider-progress" for event in raw["events"]):
            entry.pop("api_blocked", None)
        entry["api_cursor"] = raw["scanned"]
        entry["last_api_check"] = now
        entry["next_api_check"] = now + self.plan["api_interval_seconds"]

    def ensure_runner(self, task, entry, experiment):
        run = experiment / "run"
        if not run.is_dir():
            raise ValueError(f"Missing experiment folder {task['run']}")
        current = self.workers.get(task["name"])
        if current is not None and current.poll() is None:
            return
        try:
            with run_lock(run):
                status = read_json(run / "state.json") if (run / "state.json").is_file() else None
                config = read_json(run / ("config.json" if status else "setup.json"))
                limit = status.get("round_limit", config["max_rounds"]) if status else None
                if (limit is not None and not status.get("precision_hold") and status["status"] not in TERMINAL
                        and self.plan.get("first_local_pass_only") and task["target"] > limit):
                    status["round_limit"] = task["target"]
                    write_json(run / "state.json", status)
        except ValueError as exc:
            if "cannot acquire run lock" not in str(exc):
                raise
            return
        if status and status.get("precision_hold"):
            if not entry.get("precision_hold"):
                note(task["name"], status["reason"])
            entry["precision_hold"] = True
            return
        entry.pop("precision_hold", None)
        extended = 0
        if status and status["status"] in TERMINAL:
            limit = status.get("round_limit", config["max_rounds"])
            if (limit is None or status["phase"] != "done" or status["round"] < limit
                    or not archive_complete(run, limit)):
                signature = f"{status['round']}/{limit} incomplete terminal run"
                if entry.get("run_blocked") != signature:
                    note(task["name"], signature)
                    entry["run_blocked"] = signature
                return
            if limit >= task["target"]:
                entry["done"] = True
                note(task["name"], f"{limit} rounds archived")
                return
            extended = task["target"] - limit
        now = time.time()
        finished_step = current is not None and current.returncode == 0 and self.focus_scores is not None
        if not finished_step and now - entry.get("last_launch", 0) < 100:
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = task["name"]
        command = [sys.executable, "-B", "-u", str(ROOT / "rsi.py"), "resume", str(run)]
        if self.focus_scores is not None:
            command.extend(["--steps", "1"])
        if extended:
            command.extend(["--more-rounds", str(extended)])
        env = {**os.environ, "RSI_HANDOFF_TIMEOUT": "3500"}
        with (self.folder / f"{name}-{stamp}.stdout.log").open("wb") as stdout, (
                self.folder / f"{name}-{stamp}.stderr.log").open("wb") as stderr:
            process = subprocess.Popen(command, cwd=ROOT, stdout=stdout, stderr=stderr, env=env,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.workers[name] = process
        entry["last_launch"] = now
        if extended:
            entry["extension_requested"] = extended
        note(name, f"resume PID {process.pid}" + (f", extend by {extended} rounds" if extended else ""))

    def ensure_roles(self, task, entry, remote, experiment):
        state = remote["state"]
        if entry.get("follow"):
            waited = self.bridge.call("dsh_wait_session", sessionId=task["session"],
                                      afterSeq=entry.get("follow_cursor", 0), timeoutMs=600, maxMessages=1)
            if "cursor" in waited:
                entry["follow_cursor"] = waited["cursor"]
            if waited.get("turnSettled"):
                entry.pop("follow", None)
        if (state.get("running") or state.get("queue") or remote.get("pendingInteractions")
                or entry.get("api_blocked")):
            return
        pending = active_handoff(experiment)
        if not pending and not entry.get("wake_after_api_failure"):
            return
        if ((not pending or entry.get("last_wake_request") == pending)
                and time.time() - entry.get("last_wake", 0) < 240):
            return
        text = (f"继续本会话的 CANNBench 原实验 {task['run']}，总目标 {task['target']} 轮。"
                "请接手当前 RSI 产生的真实 handoff 请求并把角色答复归档。沿用批量控制器管理的驱动和同卡两组配对协议，"
                "只接 handoff/inbox 中有效且未答复的请求。提交当前角色答案后结束本次会话轮次，"
                "下一条由控制器重新唤起。")
        if pending:
            path = experiment / "handoff/inbox" / (pending + ".json")
            request = read_json(path)["request"]
            answer = experiment / "handoff/answers" / path.name
            text += f"\n读取 {path} 的 request，按角色要求完成工作，将该请求所需的 JSON 答复写入 {answer}。"
            if request.get("precision_recovery"):
                from cannbench.precision import highlight_repair
                highlight_repair(request)
                text += f"\n当前请求 {path}。\n" + request["role_instructions"]
        sent = self.bridge.call("dsh_send_message", sessionId=task["session"], text=text, wait=False)
        entry.update(follow=True, follow_cursor=sent.get("cursor", state["cursor"]),
                     last_wake=time.time(), last_wake_request=pending)
        entry.pop("wake_after_api_failure", None)
        note(task["name"], "resumed original DeepSeek role session")

    def tick(self):
        tasks = self.plan["tasks"]
        versions_by_run = {}
        threshold = self.plan.get("prefer_score_below")
        if self.focus_scores is not None and threshold is not None:
            def priority(task):
                try:
                    versions = self.focus_scores.operator(task)["versions"]
                except (OSError, ValueError, KeyError):
                    # The normal per-task path retries and records the error.
                    return 1
                versions_by_run[task["run"]] = versions
                if any(v["correct"] for v in versions):
                    return 3
                scores = [v["score"] for v in versions if v.get("score") is not None]
                entry = self.entries.setdefault(task["name"], {} if task["existing"] else {"follow": True})
                entry["below_score_priority"] = bool(scores and max(scores) < threshold)
                if not scores:
                    return 1
                return 0 if entry["below_score_priority"] else 2
            tasks = sorted(tasks, key=priority)
        for task in tasks:
            entry = self.entries.setdefault(task["name"], {} if task["existing"] else {"follow": True})
            if entry.get("done"):
                continue
            experiment = RUNS / task["run"]
            try:
                if self.focus_scores is not None:
                    versions = (versions_by_run[task["run"]] if task["run"] in versions_by_run
                                else self.focus_scores.operator(task)["versions"])
                    passed = next((v for v in versions if v["correct"]), None)
                    if passed:
                        state = read_json(experiment / "run/state.json")
                        closing_first_pass = (not state.get("baseline") and passed["round"] == state["round"]
                                              and state["phase"] in {"assess", "supplement", "review"})
                        if not closing_first_pass:
                            if entry.get("paused_after_local_pass") != passed["version"]:
                                entry["paused_after_local_pass"] = passed["version"]
                                note(task["name"], f"paused after local pass: {passed['version']}")
                                self.save()
                            remote = self.session(task)["state"]
                            if remote.get("running"):
                                self.bridge.call("dsh_cancel_session", sessionId=task["session"])
                            continue
                entry.pop("paused_after_local_pass", None)
                handoff = experiment / "handoff"
                role_mode = (self.model_policy or {}).get("routing") == "role"
                if role_mode:
                    handoff.mkdir(exist_ok=True)
                with run_lock(handoff) if role_mode else nullcontext():
                    remote = self.session(task)
                    remote, expected_model = self.select_model(task, entry, remote, experiment)
                    self.check_provider(task, entry, remote, expected_model)
                if not entry.get("api_blocked"):
                    self.ensure_runner(task, entry, experiment)
                    if not entry.get("done") and (not entry.get("precision_hold") or active_handoff(experiment)):
                        self.ensure_roles(task, entry, remote, experiment)
                entry.pop("error", None)
            except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError) as exc:
                message = type(exc).__name__ if isinstance(exc, subprocess.SubprocessError) else str(exc)
                if entry.get("error") != message:
                    note(task["name"], message)
                    entry["error"] = message
                self.bridge = None
            self.save()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("manifest", type=Path)
    args = cli.parse_args()
    campaign = Campaign(args.manifest.resolve())
    focus = active_focus(RUNS)
    if focus:
        campaign.plan["tasks"] = [t for t in campaign.plan["tasks"] if t["run"] == focus["run"]]
        if not campaign.plan["tasks"]:
            return
        campaign.model = focus["model"]
        campaign.model_policy = None
    with run_lock(campaign.folder):
        from harness.outer_cli import sync_manifest
        from harness import outer

        def outer_step(reindex=False):
            if focus:
                return  # Batch-wide replays can schedule other operators.
            try:
                if reindex:
                    sync_manifest(args.manifest)
                plan = campaign.plan.get("outer_validation_plan")
                if not plan:
                    return
                batch = campaign.plan.get("outer_batch", campaign.folder.name)
                registry = outer.database()
                proposal = registry["batches"][batch].get("proposal")
                issued = campaign.state.setdefault("outer_validation", {})
                if proposal and registry["proposals"][proposal]["status"] == "awaiting_replay" and proposal not in issued:
                    logfile = campaign.folder / (proposal + ".validation.log")
                    with logfile.open("ab") as out:
                        process = subprocess.Popen(
                            [sys.executable, "-B", str(ROOT / "rsi.py"), "outer", "validate",
                             proposal, str((campaign.folder / plan).resolve())], cwd=ROOT,
                            stdout=out, stderr=subprocess.STDOUT,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    issued[proposal] = {"pid": process.pid, "log": logfile.name}
                    campaign.save()
            except (OSError, ValueError, KeyError) as exc:
                note("harness-review", str(exc))

        outer_step(reindex=True)
        note("campaign", f"{len(campaign.plan['tasks'])} runs, API check every "
             f"{campaign.plan['api_interval_seconds']} seconds")
        while not all(campaign.entries.get(t["name"], {}).get("done") for t in campaign.plan["tasks"]):
            campaign.tick()
            outer_step()
            time.sleep(45)
        outer_step(reindex=True)


if __name__ == "__main__":
    main()
