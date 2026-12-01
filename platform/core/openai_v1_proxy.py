"""Text-only local OpenAI protocol facade with bounded upstream and offline cache."""
from dataclasses import dataclass
import json
import math
from secrets import token_hex
import sqlite3
from time import monotonic, perf_counter, time
from uuid import uuid4

import httpx

from .ai_ecosystem import SECRET_SHAPE
from .intelligence.contextual_router import Context
from .mcp_shared_memory import initialize, upsert
from .platform_semantic_cache import Cache, SCHEMA, cache_key
from .provider_protocols import NATIVE, native_config, native_output, native_request, reported_usage
from .route_ledger import FALLBACK, retry_after
from .service import APIError
from .studio_security import contains_sensitive_content, detect_privacy_text


@dataclass
class Events:
    frames: object
    close: object = None
    finish: object = None

    def write(self, handler):
        handler.close_connection = True
        delivered = False
        client_disconnected = False
        try:
            handler.send_response(200)
            for name, value in (("Content-Type", "text/event-stream; charset=utf-8"),
                                ("Cache-Control", "no-cache"), ("Connection", "close"),
                                ("X-Content-Type-Options", "nosniff")):
                handler.send_header(name, value)
            if getattr(handler, "studio_traceparent", None):
                handler.send_header("traceparent", handler.studio_traceparent)
            handler.end_headers()
            for frame in self.frames:
                handler.wfile.write(frame)
                handler.wfile.flush()
            delivered = True
        except (ConnectionError, TimeoutError):
            client_disconnected = True
            raise
        finally:
            try:
                self.frames.close()
            finally:
                try:
                    if self.close is not None:
                        self.close()
                finally:
                    if self.finish is not None:
                        notify_finish(self.finish, delivered, client_disconnected)


def event(document):
    return b"data: " + json.dumps(document, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n\n"


DONE = b"data: [DONE]\n\n"


def notify_finish(finish, delivered, cancelled):
    try:
        finish(delivered, cancelled=cancelled)
    except TypeError:
        finish(delivered)


def failure(status, code):
    return status, {"error": {"message": code, "code": code, "type": code}}


def screening_payload(value):
    accepted = {"model", "messages", "stream", "max_tokens", "max_completion_tokens", "temperature"}
    messages = value.get("messages")
    if (set(value) - accepted or not isinstance(messages, list) or not 1 <= len(messages) <= 20
            or type(value.get("stream", False)) is not bool
            or any(not isinstance(row, dict) or set(row) != {"role", "content"}
                   or row["role"] not in ("system", "user", "assistant")
                   or not isinstance(row["content"], str) for row in messages)
            or sum(len(row["content"]) for row in messages) > 48000):
        raise APIError(400, "INVALID_CHAT_REQUEST")
    model = value.get("model", "auto")
    if model not in ("auto", "deepseek", "bailian", "grokbot", *NATIVE):
        raise APIError(400, "UNKNOWN_LOCAL_MODEL")
    tokens = value.get("max_completion_tokens", value.get("max_tokens", 512))
    temperature = value.get("temperature", 0)
    if (type(tokens) is not int or not 1 <= tokens <= 4096 or type(temperature) not in (int, float)
            or not math.isfinite(temperature) or not 0 <= temperature <= 2):
        raise APIError(400, "INVALID_CHAT_REQUEST")
    return {"model": model, "messages": messages, "stream": value.get("stream", False),
            "max_tokens": tokens, "temperature": temperature}


def token_usage(document):
    return reported_usage("deepseek", document)


def bounded_lines(response):
    buffer = bytearray()
    size, start = 0, perf_counter()
    for chunk in response.iter_bytes():
        size += len(chunk)
        if size > 768000 or perf_counter() - start > 35:
            raise ValueError("response budget exceeded")
        buffer.extend(chunk)
        while (index := buffer.find(b"\n")) >= 0:
            part = bytes(buffer[:index]).rstrip(b"\r")
            del buffer[:index + 1]
            if part.startswith(b"data:"):
                yield part[5:].strip()
        if len(buffer) > 65536:
            raise ValueError("frame budget exceeded")


class LocalCompletions:
    def __init__(self, evolution, aggregation, credentials, connectivity, env, memory, *, transport=None):
        self.evolution, self.gateway = evolution, evolution.gw
        self.aggregation, self.credentials, self.connectivity = aggregation, credentials, connectivity
        self.env = env
        self.client = httpx.Client(trust_env=False, follow_redirects=False, transport=transport,
                                   timeout=httpx.Timeout(12, connect=1.25))
        self.cache = Cache(self.gateway)
        with self.gateway.transaction() as db:
            db.execute(SCHEMA)
            self.cache.purge_invalid(db)
            initialize(db)
            upsert(db, {"key": "platform-2.0", "tag": "红线", "content": memory}, seed=True)
        self.aggregation.bind_v1_receipts(self.gateway)

    def close(self):
        self.client.close()

    def sensitive(self, value, extra=()):
        keys = [item.key for name in ("deepseek", "bailian") if (item := self.credentials.get(name))]
        local_token = self.env("LOCAL_BRIDGE_API_KEY")
        if local_token:
            keys.append(local_token)
        keys.extend(config.key for name in NATIVE if (config := native_config(self.env, name)))
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return bool(SECRET_SHAPE.search(text) or contains_sensitive_content(value, forbidden=(*keys, *extra)))

    def grok_bridge(self):
        raw = self.env("GROKBOT_COMPLETIONS_URL")
        if not raw:
            return None
        try:
            url = httpx.URL(raw)
            if (url.scheme == "http" and url.host == "127.0.0.1" and url.port not in (None, 18767)
                    and url.path == "/v1/chat/completions" and not url.userinfo and not url.query and not url.fragment):
                return (raw, self.env("LOCAL_BRIDGE_API_KEY"), "grokbot")
        except (ValueError, httpx.InvalidURL):
            pass
        return None

    def models(self):
        names = [name for name in ("deepseek", "bailian") if self.credentials.get(name)]
        names.extend(name for name in NATIVE if native_config(self.env, name))
        if self.grok_bridge():
            names.append("grokbot")
        return {"object": "list", "data": [{"id": name, "object": "model", "owned_by": "18767"} for name in names]}

    def targets(self, model):
        available = self.aggregation.route_availability()
        found = []
        if model in ("auto", "grokbot") and "grokbot" in available and (bridge := self.grok_bridge()):
            found.append(("grokbot", *bridge))
        for name in ("deepseek", "bailian"):
            if (model in ("auto", name) and name in available and self.connectivity.allows(name) and self.aggregation.accepts(name)
                    and (item := self.credentials.get(name))):
                found.append((name, item.base + "/chat/completions", item.key, item.model))
        native_urls = {"gemini": "https://generativelanguage.googleapis.com/v1beta",
                       "anthropic": "https://api.anthropic.com/v1/messages"}
        for name, url in native_urls.items():
            if (model in ("auto", name) and name in available and self.connectivity.allows(name)
                    and (config := native_config(self.env, name))):
                found.append((name, url, config.key, config.model))
        if model != "auto":
            return found
        return self.aggregation.order_v1_targets(found)

    @staticmethod
    def result(text, model, finish="stop"):
        return {"id": "chatcmpl-" + uuid4().hex, "object": "chat.completion", "created": int(time()), "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": finish}]}

    def cached_stream(self, doc):
        choice = doc["choices"][0]
        common = {**doc, "object": "chat.completion.chunk"}
        yield event({**common, "choices": [{"index": 0, "delta": choice["message"], "finish_reason": None}]})
        yield event({**common, "choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]})
        yield DONE

    def save(self, key, doc, status):
        try:
            self.cache.put(key, doc, status=status)
        except sqlite3.OperationalError:
            pass

    def streams(self, response, token, terminal, vendor):
        collected = ""
        native = vendor in NATIVE
        identity = self.result("", vendor)
        common = {key: identity[key] for key in ("id", "created", "model")} | {"object": "chat.completion.chunk"}
        finish = None
        try:
            for raw in bounded_lines(response):
                if raw == b"[DONE]":
                    if self.sensitive(collected, (token,)):
                        raise ValueError("unsafe upstream response")
                    terminal["ok"] = True
                    yield DONE
                    return
                frame = json.loads(raw)
                if self.sensitive(frame, (token,)) or frame.get("error"):
                    raise ValueError("invalid upstream frame")
                terminal["usage"] = reported_usage(vendor, frame, terminal.get("usage"))
                if native:
                    text, reason, ended = native_output(vendor, frame, streaming=True)
                    collected += text
                    if self.sensitive(collected[-4096:], (token,)):
                        raise ValueError("unsafe upstream response")
                    finish = reason or finish
                    if text:
                        yield event({**common, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]})
                    if ended:
                        break
                    continue
                choices = frame.get("choices", [])
                if choices:
                    choice = choices[0]
                    collected += choice.get("delta", {}).get("content") or ""
                    if self.sensitive(collected[-4096:], (token,)):
                        raise ValueError("unsafe upstream response")
                yield b"data: " + raw + b"\n\n"
            if native and finish and (vendor == "gemini" or ended):
                terminal["ok"] = True
                yield event({**common, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
                if terminal["usage"]:
                    yield event({**common, "choices": [], "usage": terminal["usage"]})
                yield DONE
                return
            terminal["error"] = True
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError):
            terminal["error"] = True
        yield event({"error": {"code": "stream_interrupted", "message": "stream_interrupted"}})

    def complete(self, value, actor, actor_token, *, cancel=None, deadline=None, trace_id=None):
        started = perf_counter()
        trace_id = trace_id or token_hex(16)
        payload = screening_payload(value)
        key = cache_key(actor, payload)
        cache = "skip" if key is None else "miss"
        attempts = []

        def record(status, outcome, usage=None, finish_reason=None, sse_complete=None, interrupt_class=None):
            self.aggregation.record_v1(elapsed=perf_counter() - started, status=status, outcome=outcome,
                                       cache=cache, usage=usage, attempts=attempts, trace_id=trace_id,
                                       finish_reason=finish_reason, sse_complete=sse_complete,
                                       interrupt_class=interrupt_class)

        def reject(status, code):
            record(status, code)
            return failure(status, code)

        def stopped():
            if cancel is not None and cancel.is_set():
                return (499, "DISPATCH_CANCELLED")
            if deadline is not None and monotonic() >= deadline:
                return (504, "DISPATCH_TIMEOUT")
            return None

        def reject_stopped(stopped_result):
            if stopped_result[1] == "DISPATCH_CANCELLED":
                return reject(499, "client_disconnected")
            return reject(*stopped_result)

        if stopped_result := stopped():
            return reject_stopped(stopped_result)
        if self.sensitive(payload, (actor_token,)):
            cache = "skip"
            return reject(400, "invalid_sensitive_content")
        if cached := self.cache.get(key):
            cache = "hit"
            if payload["stream"]:
                return 200, Events(self.cached_stream(cached), finish=lambda delivered, cancelled=False:
                                   record(499 if cancelled or not delivered else 200,
                                          "client_disconnected" if cancelled or not delivered else "completed"))
            record(200, "completed")
            return 200, cached
        if any(detect_privacy_text(row["content"]) for row in payload["messages"]):
            return reject(403, "privacy_local_only")
        if payload["model"] == "grokbot" and not self.grok_bridge():
            return reject(503, "local_bridge_unavailable")

        last = "upstream_unavailable" if self.connectivity.connected() else "offline_mode"
        for name, url, token, model in self.targets(payload["model"]):
            if stopped_result := stopped():
                if stopped_result[1] == "DISPATCH_CANCELLED":
                    return reject(499, "client_disconnected")
                return reject_stopped(stopped_result)
            headers = {"Authorization": "Bearer " + token} if token else {}
            outgoing = {**payload, "model": model}
            if payload["stream"] and name in ("deepseek", "bailian"):
                outgoing["stream_options"] = {"include_usage": True}
            reply = None
            attempt_started = perf_counter()
            attempt = {"slot": name, "status": None, "ok": False}
            cooldown = self.aggregation.route_cooldowns().get(name, (None, None))
            _, _, explanation = self.aggregation.route_health.snapshot(
                name, credential=True, kind=cooldown[0], until_at=cooldown[1], now=self.aggregation.clock())
            attempt["health"] = {
                "score": explanation["score"], "eligible": explanation["eligible"],
                "reasons": explanation["reasons"], "p95_ms": explanation["p95_ms"],
                "failure_rate": explanation["failure_rate"], "in_flight": explanation["in_flight"],
                "queue_lag_ms": explanation["queue_lag_ms"], "cooldown_state": explanation["cooldown_state"],
            }
            attempts.append(attempt)
            self.aggregation.begin_v1(name, (attempt_started - started) * 1000)

            def finish_attempt():
                if "ms" in attempt:
                    return
                elapsed = perf_counter() - attempt_started
                attempt["ms"] = round(elapsed * 1000, 3)
                if attempt.get("outcome") != "client_disconnected":
                    self.aggregation.record_call(name, Context(), elapsed=elapsed, failed=not attempt["ok"],
                                                 sample=False)

            try:
                if name in NATIVE:
                    url, headers, outgoing = native_request(name, url, model, token, payload)
                options = {} if deadline is None else {
                    "timeout": httpx.Timeout(max(.05, min(12, deadline-monotonic())), connect=1.25)}
                request = self.client.build_request("POST", url, headers=headers, json=outgoing, **options)
                reply = self.client.send(request, stream=True)
                if cancel is not None:
                    cancel.register(reply.close)
                attempt["status"] = reply.status_code
                self.connectivity.succeeded(name)
                if not reply.is_success:
                    attempt["retry_after"] = retry_after(reply.headers.get("Retry-After"), self.aggregation.clock())
                    if reply.status_code not in FALLBACK:
                        status = reply.status_code if 400 <= reply.status_code <= 499 else 502
                        finish_attempt()
                        return reject(status, "upstream_rejected")
                    last = "upstream_unavailable"
                    continue
                if payload["stream"] and "text/event-stream" in reply.headers.get("content-type", ""):
                    response, reply = reply, None
                    terminal = {}

                    def finish_stream(delivered, cancelled=False):
                        cancelled = cancelled or (cancel is not None and cancel.is_set())
                        if cancelled:
                            attempt["ok"] = False
                            status, outcome = 499, "client_disconnected"
                        else:
                            attempt["ok"] = terminal.get("ok", False)
                            status, outcome = ((502, "upstream_error") if terminal.get("error") else
                                               (200, "completed") if delivered else (499, "client_disconnected"))
                        attempt["outcome"] = outcome
                        finish_attempt()
                        record(status, outcome, terminal.get("usage"))

                    def close_stream():
                        try:
                            response.close()
                        finally:
                            if cancel is not None:
                                cancel.unregister(response.close)

                    return 200, Events(self.streams(response, token, terminal, name), close_stream, finish_stream)
                raw = bytearray()
                body_started = perf_counter()
                for chunk in reply.iter_bytes():
                    if stopped_result := stopped():
                        break
                    raw.extend(chunk)
                    if len(raw) > 512000 or perf_counter() - body_started > 15:
                        raise ValueError("response budget exceeded")
                if stopped_result := stopped():
                    if stopped_result[1] == "DISPATCH_CANCELLED":
                        attempt["outcome"] = "client_disconnected"
                        return reject(499, "client_disconnected")
                    return reject_stopped(stopped_result)
                doc = json.loads(raw)
                if name in NATIVE:
                    text, finish, _ = native_output(name, doc, streaming=False)
                else:
                    choice = doc["choices"][0]
                    text, finish = choice["message"]["content"], choice.get("finish_reason")
                if not isinstance(text, str) or self.sensitive(doc, (token,)):
                    raise ValueError("unsafe response")
                result = self.result(text, name, finish or "stop")
                attempt["ok"] = True
                attempt["finish_reason"] = finish or "stop"
                attempt["event"] = "done"
                attempt["trace_id"] = trace_id
                usage = reported_usage(name, doc)
            except httpx.TimeoutException:
                if cancel is not None and cancel.is_set():
                    attempt["outcome"] = "client_disconnected"
                    return reject(499, "client_disconnected")
                attempt["outcome"] = "upstream_error"
                last = "upstream_timeout"
                continue
            except httpx.HTTPError:
                if cancel is not None and cancel.is_set():
                    attempt["outcome"] = "client_disconnected"
                    return reject(499, "client_disconnected")
                self.connectivity.failed(name)
                attempt["outcome"] = "upstream_error"
                last = "upstream_error"
                continue
            except (ValueError, KeyError, IndexError, TypeError):
                attempt["outcome"] = "upstream_error"
                finish_attempt()
                return reject(502, "upstream_error")
            finally:
                try:
                    if reply is not None:
                        if cancel is not None:
                            cancel.unregister(reply.close)
                        reply.close()
                    if reply is not None or attempt["status"] is None:
                        finish_attempt()
                finally:
                    self.aggregation.end_v1(name)
            if payload["stream"]:
                return 200, Events(self.cached_stream(result), finish=lambda delivered, cancelled=False: record(
                    499 if cancelled or not delivered else 200,
                    "client_disconnected" if cancelled or not delivered else "completed", usage))
            if finish:
                self.save(key, result, attempt["status"])
            record(200, "completed", usage)
            return 200, result
        if stopped_result := stopped():
            return reject_stopped(stopped_result)
        return reject(503, last)
