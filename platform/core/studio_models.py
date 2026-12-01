"""Studio model adapters with pre-stream privacy gates, sticky provenance, full-field secret screening, Meta-Router, hedging, and memory."""

from __future__ import annotations

from contextlib import closing, suppress
from dataclasses import dataclass
from hashlib import sha256
from hmac import digest as hmac_digest
import json
import os
from http.client import HTTPException, IncompleteRead
from secrets import token_bytes
import socket
from threading import BoundedSemaphore
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import uuid4

from .ai_ecosystem import _open_verified, _valid_model, _http_failure, _timed_out
from .ai_project_memory import redact_local_paths, redact_secrets
from .egress_causal_gate import EgressObservation, EgressState, TransportFault, classify_error
from .egress_mesh import EgressMesh
from .flight_recorder import traceparent
from .service import APIError
from .studio_context import cacheable_messages, stable_history
from .studio_resilience import CancelToken, HedgedStreamExecutor, is_recoverable
from .studio_router import MetaRouter, build_auto_candidates, classify_intent
from .studio_security import (
    StudioProvenanceStore,
    contains_sensitive_content,
    enforce_cloud_privacy_gate,
    evaluate_privacy,
    is_private_label,
    merge_sticky_privacy,
    normalize_privacy_label,
    normalize_source_refs,
    screen_and_whitelist_dict,
)
from .studio_stream import elapsed_ms


PROVIDERS = {
    "deepseek": ("DeepSeek", "https://api.deepseek.com/chat/completions"),
    "openai": ("OpenAI", "https://api.openai.com/v1/chat/completions"),
    "ollama": ("Ollama", "http://127.0.0.1:11434/api/chat"),
    "codex": ("Codex CLI", "local-cli://codex"),
}
OLLAMA_TAGS = "http://127.0.0.1:11434/api/tags"
MAX_RESPONSE = 512 * 1024
ALLOWED_COMPLETE_FIELDS = frozenset({"content", "model", "provider", "turn_id", "privacy", "cached"})


def _screen_http_error_body(exc: HTTPError, forbidden) -> None:
    try:
        with closing(exc):
            body = exc.read(MAX_RESPONSE + 1)
            length = exc.headers.get("Content-Length") if exc.headers is not None else None
            if not isinstance(body, bytes) or (length is not None and len(body) <= MAX_RESPONSE and len(body) != int(length)):
                raise ValueError("Incomplete upstream error body")
    except Exception as read_error:
        raise APIError(502, "STUDIO_UPSTREAM_ERROR_BODY_UNVERIFIED") from read_error
    if len(body) > MAX_RESPONSE or contains_sensitive_content(
        body.decode("utf-8", errors="replace"), forbidden=forbidden
    ):
        raise APIError(502, "STUDIO_SECRET_DETECTED")


def safe_text(value, limit, *, optional=False, forbidden=(), preserve_indent=False):
    if not isinstance(value, str):
        raise APIError(400, "STUDIO_INVALID_TEXT")
    cleaned = value.strip("\r\n") if preserve_indent else value.strip()
    if ((not optional and not cleaned.strip()) or len(cleaned) > limit
            or any(not char.isprintable() and char not in "\t\r\n" for char in cleaned)):
        raise APIError(400, "STUDIO_INVALID_TEXT")
    if contains_sensitive_content(cleaned, forbidden=forbidden):
        raise APIError(400, "STUDIO_SECRET_DETECTED")
    return cleaned


def valid_model(provider, model):
    return _valid_model(model) and (provider != "ollama" or not model.casefold().endswith(("-cloud", ":cloud")))


def _build_response_closer(response):
    """Build a closer that shuts down underlying socket (if any) and closes response so blocked readline unblocks."""
    def _close():
        raw_fp = getattr(response, "fp", None)
        raw_sock = getattr(raw_fp, "raw", None)
        sock = getattr(raw_sock, "_sock", None) or getattr(raw_fp, "_sock", None)
        if sock is not None:
            with suppress(Exception):
                sock.shutdown(socket.SHUT_RDWR)
            with suppress(Exception):
                sock.close()
        closer = getattr(response, "close", None)
        if callable(closer):
            with suppress(Exception):
                closer()
    return _close


@dataclass
class PreparedStream:
    start: float
    turn_id: str
    workspace_id: str
    account_id: str
    primary: dict | None
    candidates: list[dict]
    keys: dict[str, str]
    all_forbidden: tuple[str, ...]
    history: list[dict]
    folded_history: list[dict]
    latest_user: str
    effective_instruction: str
    eff_privacy: str
    cache_scope: str
    source_refs: list[dict]
    cached_hit: dict | None = None


class ModelChannels:
    def __init__(
        self,
        vault,
        *,
        open_request=_open_verified,
        local_open=None,
        router=None,
        memory=None,
        folder=None,
        provenance=None,
        codex_adapter=None,
        scratch_root=None,
        egress_mesh=None,
    ):
        self.vault = vault
        self._open = open_request
        self._local_open = local_open or open_request
        self.egress = egress_mesh or EgressMesh.configured(self._local_open, self._open)
        if egress_mesh is None and os.environ.get("JJH_PLATFORM_V2") == "1":
            self.egress._probe_origin = urlsplit("https://api.deepseek.com")
        self.egress.start()
        self._prompt_salt = token_bytes(32)
        self._slots = BoundedSemaphore(6)
        self.router = router or MetaRouter()
        self.memory = memory
        self.folder = folder
        self.provenance: StudioProvenanceStore | None = provenance
        if codex_adapter is not None:
            self.codex = codex_adapter
        elif open_request is _open_verified:
            from .codex_adapter import CodexCliAdapter

            self.codex = CodexCliAdapter(scratch_root=scratch_root)
        else:
            self.codex = None
        self.executor = HedgedStreamExecutor(self.router, attempt_fn=self._attempt)

    def _codex_available(self) -> bool:
        return bool(self.codex is not None and self.codex.is_available())

    def _prompt_namespace(self, workspace, account, privacy):
        scope = json.dumps([workspace, account, privacy], separators=(",", ":")).encode()
        return hmac_digest(self._prompt_salt, scope, "sha256").hex()[:20]

    def configuration(self):
        credentials = getattr(getattr(self, "aggregation", None), "platform_credentials", None)
        keys = self.vault.read() if credentials is None else {"deepseek": item.key} if (item := credentials.get("deepseek")) else {}
        items = []
        for name, (label, _) in PROVIDERS.items():
            if name == "codex":
                probe = (
                    self.codex.probe()
                    if self.codex is not None
                    else {
                        "installed": False, "logged_in": False, "available": False,
                        "version": "", "auth_mode": "", "binary_name": "", "status_label": "未安装",
                    }
                )
                items.append({
                    "id": name,
                    "label": label,
                    "local": False,
                    "cli_managed": True,
                    "configured": bool(probe.get("available")),
                    "key_hint": str(probe.get("status_label") or "未就绪"),
                    "cli_status": probe,
                })
            else:
                items.append({
                    "id": name,
                    "label": label,
                    "local": name == "ollama",
                    "configured": name in keys,
                    "key_hint": "sk-****" + keys[name][-4:] if name in keys else "",
                })
        return items

    def _request(self, url, *, payload=None, key="", timeout=55, provider="ollama", privacy="standard",
                 forbidden=(), observation=None):
        observation = observation if observation is not None else EgressObservation()
        if payload is not None and not url.startswith("http://127.0.0.1:"):
            enforce_cloud_privacy_gate(provider, payload, privacy=privacy)
        headers = {"Accept": "application/json"}
        data = None
        if key:
            headers["Authorization"] = "Bearer " + key
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload, ensure_ascii=False).encode()
        if not self._slots.acquire(blocking=False):
            raise APIError(429, "STUDIO_MODELS_BUSY")
        raw = b""
        try:
            with self.egress.open(Request(url, data=data, headers=headers), timeout=timeout,
                                  observation=observation) as response:
                raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                # Oversized response body cannot be safely verified as secret-free -> fail-closed!
                raise APIError(502, "STUDIO_SECRET_DETECTED")
            doc = json.loads(raw)
            if contains_sensitive_content(doc, forbidden=forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED")
            if not isinstance(doc, dict):
                raise ValueError
            return doc
        except HTTPError as exc:
            _screen_http_error_body(exc, forbidden)
            raise _http_failure(exc.code) from None
        except IncompleteRead:
            observation.transport_fault()
            raise TransportFault(ambiguous=payload is not None) from None
        except (URLError, OSError) as exc:
            classify_error(exc, observation)
            reason = getattr(exc, "reason", exc)
            if _timed_out(reason):
                raise APIError(504, "AI_CHANNEL_TIMEOUT") from None
            code = "STUDIO_OLLAMA_OFFLINE" if url.startswith("http://127.0.0.1:") else "AI_CHANNEL_UNAVAILABLE"
            raise APIError(503, code) from None
        except (ValueError, RecursionError, HTTPException):
            observation.reached_model(fault=True)
            if raw and (len(raw) > MAX_RESPONSE or contains_sensitive_content(
                raw.decode("utf-8", errors="replace"), forbidden=forbidden
            )):
                raise APIError(502, "STUDIO_SECRET_DETECTED") from None
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE") from None
        finally:
            self._slots.release()
            observation.record()

    def ollama_models(self):
        raw = self._request(OLLAMA_TAGS, timeout=2).get("models")
        if not isinstance(raw, list):
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
        return sorted({
            item["name"] for item in raw
            if isinstance(item, dict) and valid_model("ollama", item.get("name"))
            and not item.get("remote_host") and not item.get("remote_model")
        })[:100]

    def _safe_ollama_models(self) -> list[str]:
        try:
            return self.ollama_models()
        except APIError:
            return []

    def _endpoint(self, provider):
        credentials = getattr(getattr(self, "aggregation", None), "platform_credentials", None)
        if credentials and provider in {"openai", "grok_api"}:
            raise APIError(503, "STUDIO_AGGREGATION_SLOT_HELD")
        if credentials and provider in {"deepseek", "bailian"} and (item := credentials.get(provider)):
            return item.base + "/chat/completions"
        if provider in PROVIDERS:
            return PROVIDERS[provider][1]
        from .aggregation_probes import cloud_endpoint
        try:
            return cloud_endpoint(provider, "chat/completions")
        except ValueError:
            raise APIError(409, "STUDIO_CHANNEL_CONFIGURATION") from None

    def _context(self, messages, forbidden):
        if not isinstance(messages, list) or not 1 <= len(messages) <= 40:
            raise APIError(400, "STUDIO_INVALID_MESSAGES")
        keys = self.vault.read()
        credentials = getattr(getattr(self, "aggregation", None), "platform_credentials", None)
        if credentials is not None:
            keys = {provider: item.key for provider in ("deepseek", "bailian") if (item := credentials.get(provider))}
        elif getattr(self, "aggregation", None) is not None:
            from .aggregation_probes import SECRET, setting
            keys = dict(keys)
            for provider, name in (("deepseek", "DEEPSEEK_API_KEY"), ("grok_api", "XAI_API_KEY"),
                                   ("bailian", "DASHSCOPE_API_KEY")):
                if (value := setting(name)) and SECRET.fullmatch(value):
                    keys.setdefault(provider, value)
        forbidden = (*forbidden, *keys.values())
        history = []
        msg_turn_refs: list[dict] = []
        total = 0
        for message in messages:
            if (not isinstance(message, dict) or set(message) - {"privacy", "turn_id"} != {"role", "content"}
                    or message["role"] not in ("user", "assistant")):
                raise APIError(400, "STUDIO_INVALID_MESSAGES")
            msg_privacy = normalize_privacy_label(message.get("privacy")) if "privacy" in message else "standard"
            # Preserve leading indentation verbatim in normal chat messages!
            text = safe_text(message["content"], 8500, forbidden=forbidden, preserve_indent=True)
            total += len(text)
            entry = {"role": message["role"], "content": redact_local_paths(text)}
            if msg_privacy != "standard":
                entry["privacy"] = msg_privacy
            if "turn_id" in message and message["turn_id"] is not None:
                tid = message["turn_id"]
                if not isinstance(tid, str) or not tid.strip():
                    raise APIError(400, "STUDIO_INVALID_MESSAGES")
                msg_turn_refs.append({"kind": "turn", "id": tid.strip()})
            history.append(entry)
        if total > 36000 or history[-1]["role"] != "user":
            raise APIError(400, "STUDIO_INVALID_MESSAGES")

        return keys, forbidden, history, msg_turn_refs

    def _resolve_lineage(self, workspace_id: str, account_id: str, source_refs) -> tuple[str, list[dict]]:
        refs = normalize_source_refs(source_refs) if source_refs else []
        if not refs or self.provenance is None:
            return "standard", refs
        return self.provenance.resolve_and_inherit(workspace_id, account_id, refs)

    def _register_turn_provenance(
        self,
        *,
        turn_id: str,
        workspace_id: str,
        account_id: str,
        privacy: str,
        source_refs: list[dict],
        content: str = "",
    ) -> str:
        if self.provenance is None:
            return privacy
        digest = sha256(content.encode("utf-8")).hexdigest() if content else ""
        rec = self.provenance.register(
            kind="turn",
            record_id=turn_id,
            workspace_id=workspace_id,
            account_id=account_id,
            privacy=privacy,
            revision=1,
            source_refs=source_refs,
            content_sha256=digest,
        )
        return rec["privacy"]

    def _payload(self, agent, history, keys, forbidden, instruction, max_tokens, *, stream, privacy="standard",
                 workspace="default", account="operator"):
        provider, model = agent["provider"], agent["model"]
        eff_privacy = evaluate_privacy(
            messages=history,
            instruction=(instruction or "") + "\n" + str(agent.get("instructions", "")),
            explicit_label=privacy,
        )
        enforce_cloud_privacy_gate(provider, None, privacy=eff_privacy)

        if provider == "ollama" and model not in self.ollama_models():
            raise APIError(409, "STUDIO_OLLAMA_MODEL_MISSING")
        if provider == "codex":
            if not self._codex_available():
                raise APIError(503, "STUDIO_CODEX_UNAVAILABLE")
        elif provider != "ollama" and provider not in keys:
            raise APIError(409, "STUDIO_KEY_REQUIRED")
        system = safe_text(agent.get("instructions", ""), 1600, optional=True, forbidden=forbidden)
        prompt = "你是 JJH Studio 的助手。用中文回答。只生成文本，不执行命令。不要返回凭据或本机个人目录。"
        if system:
            prompt += "\n" + redact_local_paths(system)
        if instruction and not stream:
            prompt += "\n" + instruction
        namespace = self._prompt_namespace(workspace, account, eff_privacy) if provider == "ollama" else ""
        messages = cacheable_messages(prompt, history, late_context=instruction if stream else "", namespace=namespace)
        payload = {"model": model, "messages": messages, "stream": stream}
        enforce_cloud_privacy_gate(provider, payload, privacy=eff_privacy)
        if provider == "ollama":
            payload["options"] = {"num_predict": max_tokens}
        elif provider == "openai":
            payload["max_completion_tokens"] = max_tokens
        else:
            payload["max_tokens"] = max_tokens
        return payload

    def complete(
        self,
        agent,
        messages,
        *,
        instruction="",
        forbidden=(),
        max_tokens=2048,
        privacy="standard",
        workspace_id="default",
        account_id="operator",
        source_refs=(),
        turn_id: str | None = None,
        causal=None,
    ):
        keys, all_forbidden, history, msg_turn_refs = self._context(messages, forbidden)
        tid = turn_id or ("trn_" + uuid4().hex)
        combined_refs = [*normalize_source_refs(source_refs), *msg_turn_refs]
        reused_turn_priv = "standard"
        if turn_id and self.provenance is not None:
            existing_turn = self.provenance.get("turn", tid, workspace_id=workspace_id, account_id=account_id)
            if existing_turn is not None:
                reused_turn_priv, _ = self._resolve_lineage(workspace_id, account_id, [{"kind": "turn", "id": tid}])
                reused_turn_priv = merge_sticky_privacy(reused_turn_priv, existing_turn.get("privacy"))
                combined_refs = [*combined_refs, *normalize_source_refs(existing_turn.get("source_refs"))]
        lineage_priv, resolved_refs = self._resolve_lineage(workspace_id, account_id, combined_refs)
        eff_privacy = evaluate_privacy(
            messages=history,
            instruction=(instruction or "") + "\n" + str(agent.get("instructions") or ""),
            explicit_label=merge_sticky_privacy(privacy, lineage_priv, reused_turn_priv),
        )
        payload = self._payload(
            agent, history, keys, all_forbidden, instruction, max_tokens,
            stream=False, privacy=eff_privacy, workspace=workspace_id, account=account_id,
        )
        provider, model = agent["provider"], agent["model"]
        t0 = monotonic()
        observation = causal if causal is not None else EgressObservation()
        feedback = agent.get("_route_feedback")
        if provider == "codex":
            try:
                codex_res = self.codex.complete_chat(
                    history,
                    model=model,
                    instruction=(str(agent.get("instructions") or "") + "\n" + str(instruction or "")).strip(),
                    forbidden=all_forbidden,
                    privacy=eff_privacy,
                    allow_cloud=True,
                    workspace_id=workspace_id,
                    account_id=account_id,
                )
            except APIError as exc:
                if is_recoverable(exc):
                    self.router.record_failure(
                        provider, model,
                        rate_limited=(exc.code == "AI_CHANNEL_RATE_LIMITED"),
                        timeout=(exc.code == "AI_CHANNEL_TIMEOUT"), egress=observation, feedback=feedback,
                    )
                raise
            clean = redact_local_paths(redact_secrets(codex_res["content"])).strip("\r\n")[:8500]
            if not clean.strip() or contains_sensitive_content(clean, forbidden=all_forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED")
            tid = turn_id or ("trn_" + uuid4().hex)
            final_privacy = merge_sticky_privacy(
                eff_privacy,
                evaluate_privacy(document=clean, explicit_label=eff_privacy),
            )
            final_privacy = self._register_turn_provenance(
                turn_id=tid,
                workspace_id=workspace_id,
                account_id=account_id,
                privacy=final_privacy,
                source_refs=resolved_refs,
                content=clean,
            )
            elapsed = max(1.0, (monotonic() - t0) * 1000.0)
            observation.reached_model()
            self.router.record_success(provider, model, completion_ms=elapsed, chars=len(clean), total_ms=elapsed,
                                       egress=observation, feedback=feedback)
            return screen_and_whitelist_dict(
                {"content": clean, "model": codex_res["model"], "provider": "codex", "turn_id": tid, "privacy": final_privacy},
                allowed_fields=ALLOWED_COMPLETE_FIELDS,
                forbidden=all_forbidden,
            )
        try:
            reply = self._request(
                self._endpoint(provider), payload=payload, key=keys.get(provider, ""),
                provider=provider, privacy=eff_privacy, forbidden=all_forbidden, observation=observation,
            )
        except APIError as exc:
            if is_recoverable(exc):
                self.router.record_failure(
                    provider, model,
                    rate_limited=(exc.code == "AI_CHANNEL_RATE_LIMITED"),
                    timeout=(exc.code == "AI_CHANNEL_TIMEOUT"), egress=observation, feedback=feedback,
                )
            raise
        # Full-payload decoded sensitive-content screening across EVERY field of upstream reply!
        if contains_sensitive_content(reply, forbidden=all_forbidden):
            raise APIError(502, "STUDIO_SECRET_DETECTED")
        try:
            message = reply["message"] if provider == "ollama" else reply["choices"][0]["message"]
            text = message["content"]
            if not isinstance(text, str) or not text.strip():
                raise ValueError
        except (IndexError, KeyError, TypeError, ValueError):
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE") from None
        if contains_sensitive_content(message, forbidden=all_forbidden) or contains_sensitive_content(text, forbidden=all_forbidden):
            raise APIError(502, "STUDIO_SECRET_DETECTED")
        # Preserve leading indentation of first line (strip only outer CR/LF)!
        clean = redact_local_paths(redact_secrets(text)).strip("\r\n")[:8500]
        if not clean.strip() or contains_sensitive_content(clean, forbidden=all_forbidden):
            raise APIError(502, "STUDIO_SECRET_DETECTED")

        tid = turn_id or ("trn_" + uuid4().hex)
        final_privacy = merge_sticky_privacy(
            eff_privacy,
            evaluate_privacy(document=clean, explicit_label=eff_privacy),
        )
        final_privacy = self._register_turn_provenance(
            turn_id=tid,
            workspace_id=workspace_id,
            account_id=account_id,
            privacy=final_privacy,
            source_refs=resolved_refs,
            content=clean,
        )
        elapsed = max(1.0, (monotonic() - t0) * 1000.0)
        self.router.record_success(provider, model, completion_ms=elapsed, chars=len(clean), total_ms=elapsed,
                                   egress=observation, feedback=feedback)
        return screen_and_whitelist_dict(
            {"content": clean, "model": model, "provider": provider, "turn_id": tid, "privacy": final_privacy},
            allowed_fields=ALLOWED_COMPLETE_FIELDS,
            forbidden=all_forbidden,
        )

    def complete_routed(
        self,
        primary,
        alternates,
        messages,
        *,
        instruction="",
        forbidden=(),
        allow_cloud=True,
        max_tokens=2048,
        preset="",
        workspace_id="default",
        account_id="operator",
        cache_scope="",
        privacy="standard",
        source_refs=(),
    ):
        """Meta-routed non-streaming completion with sticky provenance, privacy hard-gate, fallback, and semantic cache."""
        keys, all_forbidden, history, msg_turn_refs = self._context(messages, forbidden)
        combined_refs = [*normalize_source_refs(source_refs), *msg_turn_refs]
        lineage_priv, resolved_refs = self._resolve_lineage(workspace_id, account_id, combined_refs)
        eff_privacy = evaluate_privacy(
            messages=history,
            instruction=(instruction or "") + "\n" + str((primary or {}).get("instructions") or ""),
            explicit_label=merge_sticky_privacy(privacy, lineage_priv),
        )
        intent = classify_intent(history, preset=preset, privacy=eff_privacy)
        latest_user = history[-1]["content"]

        if cache_scope and self.memory is not None and len(history) == 1:
            hit = self.memory.cache_lookup(
                workspace_id, account_id, cache_scope, latest_user,
                privacy=eff_privacy, forbidden=all_forbidden, provenance=self.provenance,
            )
            if hit is not None:
                hit_priv = merge_sticky_privacy(eff_privacy, hit.get("privacy"))
                tid = "trn_" + uuid4().hex
                hit_priv = self._register_turn_provenance(
                    turn_id=tid, workspace_id=workspace_id, account_id=account_id,
                    privacy=hit_priv, source_refs=[*resolved_refs, *hit["source_refs"]], content=hit["content"],
                )
                return screen_and_whitelist_dict(
                    {
                        "content": hit["content"], "model": hit["model"], "provider": hit["provider"],
                        "cached": True, "turn_id": tid, "privacy": hit_priv,
                    },
                    allowed_fields=ALLOWED_COMPLETE_FIELDS,
                    forbidden=all_forbidden,
                )

        candidates = self._select_candidates(
            primary, alternates, keys, intent, allow_cloud=allow_cloud, privacy=eff_privacy,
        )
        last_error = None
        causal = EgressObservation()
        for idx, cand in enumerate(candidates):
            if causal.state != EgressState.TRANSPORT_FAULT:
                causal = EgressObservation()
            try:
                result = self.complete(
                    cand, messages, instruction=instruction, forbidden=forbidden,
                    max_tokens=max_tokens, privacy=eff_privacy,
                    workspace_id=workspace_id, account_id=account_id, source_refs=resolved_refs, causal=causal,
                )
                if cache_scope and self.memory is not None and len(history) == 1:
                    self.memory.cache_store(
                        workspace_id, account_id, cache_scope, latest_user, result["content"],
                        provider=result["provider"], model=result["model"],
                        privacy=result["privacy"], forbidden=all_forbidden,
                        source_refs=resolved_refs + [{"kind": "turn", "id": result["turn_id"]}],
                    )
                return result
            except APIError as exc:
                if not is_recoverable(exc) or idx + 1 == len(candidates):
                    raise
                last_error = exc
        raise last_error or APIError(503, "STUDIO_UNAVAILABLE")

    def _frames(self, provider, payload, key, cancel, deadline, *, privacy="standard", forbidden=(), observation=None):
        observation = observation if observation is not None else EgressObservation()
        enforce_cloud_privacy_gate(provider, payload, privacy=privacy)
        headers = {"Content-Type": "application/json",
                   "Accept": "application/x-ndjson" if provider == "ollama" else "text/event-stream"}
        if key:
            headers["Authorization"] = "Bearer " + key
        if not self._slots.acquire(blocking=False):
            raise APIError(429, "STUDIO_MODELS_BUSY")
        last_line = b""
        try:
            if cancel.is_set():
                return
            seconds = min(18, deadline - monotonic())
            if seconds <= 0:
                raise APIError(504, "AI_CHANNEL_TIMEOUT")
            if provider == "ollama" and (trace := traceparent()):
                headers["traceparent"] = trace
            req = Request(self._endpoint(provider), data=json.dumps(payload, ensure_ascii=False).encode(), headers=headers)
            with self.egress.open(req, timeout=seconds, observation=observation) as response:
                closer = _build_response_closer(response)
                if hasattr(cancel, "register"):
                    cancel.register(closer)
                try:
                    accumulated = 0
                    while not cancel.is_set():
                        if monotonic() >= deadline:
                            raise APIError(504, "AI_CHANNEL_TIMEOUT")
                        line = response.readline(96 * 1024 + 1)
                        if not line:
                            break
                        last_line = line
                        accumulated += len(line)
                        if len(line) > 96 * 1024 or accumulated > MAX_RESPONSE:
                            # Oversized frame cannot be safely verified -> fail-closed!
                            raise APIError(502, "STUDIO_SECRET_DETECTED")
                        if provider != "ollama":
                            if not line.startswith(b"data:"):
                                # Screen non-data SSE error/comment lines before ignoring
                                raw_sse = line.decode("utf-8", errors="replace")
                                if raw_sse.strip() and contains_sensitive_content(raw_sse, forbidden=forbidden):
                                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                                continue
                            line = line[5:].strip()
                            if line == b"[DONE]":
                                yield {}, True
                                return
                        if not line.strip():
                            continue
                        frame = json.loads(line)
                        # Screen ALL fields (including error payloads!) BEFORE any error routing!
                        if contains_sensitive_content(frame, forbidden=forbidden):
                            raise APIError(502, "STUDIO_SECRET_DETECTED")
                        if not isinstance(frame, dict):
                            raise ValueError
                        if frame.get("error"):
                            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
                        done = provider == "ollama" and frame.get("done") is True
                        yield frame, done
                        if done:
                            return
                finally:
                    if hasattr(cancel, "unregister"):
                        cancel.unregister(closer)
        except HTTPError as exc:
            _screen_http_error_body(exc, forbidden)
            raise _http_failure(exc.code) from None
        except IncompleteRead:
            observation.transport_fault()
            raise TransportFault(ambiguous=True) from None
        except (URLError, OSError) as exc:
            if cancel.is_set():
                return
            classify_error(exc, observation)
            if _timed_out(getattr(exc, "reason", exc)):
                raise APIError(504, "AI_CHANNEL_TIMEOUT") from None
            raise APIError(503, "AI_CHANNEL_UNAVAILABLE") from None
        except (ValueError, RecursionError, HTTPException):
            if cancel.is_set():
                return
            if last_line and (
                len(last_line) > 96 * 1024
                or contains_sensitive_content(last_line.decode("utf-8", errors="replace"), forbidden=forbidden)
            ):
                raise APIError(502, "STUDIO_SECRET_DETECTED") from None
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE") from None
        finally:
            self._slots.release()
            observation.record()

    @staticmethod
    def _delta(provider, frame):
        if provider == "ollama":
            value = frame.get("message") or {}
        else:
            choices = frame.get("choices")
            value = choices[0].get("delta") or {} if choices else {}
        if not isinstance(value, dict):
            raise ValueError
        text = value.get("content")
        if text is not None and not isinstance(text, str):
            raise ValueError
        return text or "", bool(value.get("reasoning_content") or value.get("thinking")), bool(value.get("tool_calls"))

    def _attempt(self, agent, history, keys, forbidden, instruction, cancel, start, deadline, *, privacy="standard"):
        provider, model = agent["provider"], agent["model"]
        payload = self._payload(
            agent, history, keys, forbidden, instruction, 2048,
            stream=True, privacy=privacy, workspace=agent.get("_workspace_id", "default"),
            account=agent.get("_account_id", "operator"),
        )
        if provider == "codex":
            combined_inst = (str(agent.get("instructions") or "") + "\n" + str(instruction or "")).strip()
            done_seen = False
            for ev in self.codex.stream_chat(
                history,
                model=model,
                instruction=combined_inst,
                forbidden=forbidden,
                cancel=cancel,
                start=start,
                deadline=deadline,
                privacy=privacy,
                allow_cloud=True,
                workspace_id=str(agent.get("_workspace_id") or "default"),
                account_id=str(agent.get("_account_id") or "operator"),
            ):
                if cancel.is_set():
                    return False
                if ev.get("type") == "done":
                    done_seen = True
                yield ev
            return done_seen
        observation = agent.get("_egress_observation")
        raw, sent = "", ""
        signalled = set()
        upstream_first_signalled = False
        frames = self._frames(
            provider, payload, keys.get(provider, ""), cancel, deadline,
            privacy=privacy, forbidden=forbidden, observation=observation,
        )
        try:
            for frame, done in frames:
                if cancel.is_set():
                    return False
                # Full-frame decoded sensitive-content screening across ALL fields of upstream frame!
                if frame and contains_sensitive_content(frame, forbidden=forbidden):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                label = frame.get("model")
                if valid_model(provider, label) and not contains_sensitive_content(label, forbidden=forbidden):
                    model = label
                text, thinking, tools = self._delta(provider, frame)
                if text and not upstream_first_signalled:
                    upstream_first_signalled = True
                    yield {"type": "_upstream_first_chunk", "ts": monotonic()}
                for kind, present in (("thinking", thinking), ("tool_requested", tools)):
                    if present and kind not in signalled:
                        signalled.add(kind)
                        yield {"type": "activity", "activity": kind, "elapsed_ms": elapsed_ms(start)}
                raw += text
                if contains_sensitive_content(raw, forbidden=forbidden):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                limited = len(raw) >= 6500
                if limited:
                    raw = raw[:6500]
                lines = raw.splitlines(keepends=True)
                prefix = redact_local_paths(raw if done or limited else "".join(lines[:-2]))
                if prefix and contains_sensitive_content(prefix, forbidden=forbidden):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                if prefix and not prefix.startswith(sent):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                if len(prefix) > len(sent):
                    yield {"type": "delta", "text": prefix[len(sent):]}
                    sent = prefix
                if done or limited:
                    if not raw.strip():
                        raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
                    metrics = {}
                    count, duration = frame.get("eval_count"), frame.get("eval_duration")
                    if provider == "ollama" and type(count) is int and count >= 0 and type(duration) is int and duration > 0:
                        metrics = {"tokens": count, "tokens_per_second": round(count * 1e9 / duration, 2)}
                    yield {"type": "done", "model": model, "provider": provider, "elapsed_ms": elapsed_ms(start), **metrics}
                    return True
        except APIError as exc:
            # Always screen accumulated raw buffer BEFORE letting any recoverable error trigger fallback/retry!
            if raw and exc.code != "STUDIO_SECRET_DETECTED" and contains_sensitive_content(raw, forbidden=forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED") from None
            raise
        except (AttributeError, IndexError, TypeError, ValueError):
            if raw and contains_sensitive_content(raw, forbidden=forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED") from None
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE") from None
        finally:
            frames.close()
        if raw and contains_sensitive_content(raw, forbidden=forbidden):
            raise APIError(502, "STUDIO_SECRET_DETECTED")
        if not cancel.is_set():
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
        return False

    def _select_candidates(self, primary, alternates, keys, intent, *, allow_cloud: bool, privacy: str = "standard") -> list[dict]:
        is_priv = is_private_label(privacy) or intent.privacy_local
        codex_ok = self._codex_available()
        aggregation = getattr(self, "aggregation", None)
        provider_slots = {"codex": "codex_1", "deepseek": "deepseek", "grok_api": "grok_api", "bailian": "bailian"}
        if getattr(aggregation, "platform_credentials", None) is not None:
            if primary and primary["provider"] in {"openai", "grok_api"}:
                raise APIError(503, "STUDIO_AGGREGATION_SLOT_HELD")
            alternates = [agent for agent in alternates if agent["provider"] not in {"openai", "grok_api"}]
        if aggregation is not None:
            alternates = [agent for agent in alternates if aggregation.accepts(provider_slots.get(agent["provider"]))]
            if primary and not aggregation.accepts(provider_slots.get(primary["provider"])):
                raise APIError(503, "STUDIO_AGGREGATION_SLOT_HELD")
            if allow_cloud and not is_priv:
                alternates = [*alternates, *aggregation.cloud_candidates()]
            codex_ok = codex_ok and aggregation.accepts("codex_1")

        if primary is None:
            installed_ollama = self._safe_ollama_models()
            pool = build_auto_candidates(
                alternates, installed_ollama, keys, intent,
                allow_cloud=(allow_cloud and not is_priv),
                codex_available=(codex_ok and allow_cloud and not is_priv),
            )
            if aggregation is not None:
                pool = [c for c in pool if aggregation.accepts(provider_slots.get(c["provider"]))]
            if is_priv:
                pool = [c for c in pool if c["provider"] == "ollama"]
            if not pool:
                if is_priv:
                    raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")
                if not keys and not installed_ollama and not codex_ok:
                    raise APIError(503, "STUDIO_OLLAMA_OFFLINE")
                raise APIError(409, "STUDIO_KEY_REQUIRED")
            return self.router.rank_candidates(pool, intent)[:4]

        provider = primary["provider"]
        if is_priv and provider != "ollama":
            raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")
        if provider == "codex" and not codex_ok:
            raise APIError(503, "STUDIO_CODEX_UNAVAILABLE")

        seen = {(provider, primary["model"])}
        eligible_alts = []
        has_local_backup = provider == "ollama"
        for agent in alternates:
            channel = agent["provider"]
            pair = (channel, agent["model"])
            if is_priv and channel != "ollama":
                continue
            if pair in seen:
                continue
            if channel == "codex":
                if not codex_ok or (channel != provider and not allow_cloud):
                    continue
            elif channel != "ollama" and (channel not in keys or (channel != provider and not allow_cloud)):
                continue
            seen.add(pair)
            if channel == "ollama":
                has_local_backup = True
            eligible_alts.append(agent)
        if codex_ok and allow_cloud and not is_priv and ("codex", "codex-cli") not in seen:
            seen.add(("codex", "codex-cli"))
            eligible_alts.append({
                "id": "auto-codex-codex-cli",
                "name": "Codex CLI",
                "provider": "codex",
                "model": "codex-cli",
                "instructions": "",
            })

        if not has_local_backup and self._open is _open_verified:
            installed = [m for m in self._safe_ollama_models() if not m.startswith("bge-m3")]
            for preferred in ("qwen2.5-coder:7b", "deepseek-r1:8b", *installed):
                if preferred in installed and ("ollama", preferred) not in seen:
                    seen.add(("ollama", preferred))
                    eligible_alts.append({
                        "id": f"auto-ollama-{preferred}",
                        "name": f"本地 {preferred}",
                        "provider": "ollama",
                        "model": preferred,
                        "instructions": "",
                    })
                    break

        ranked_alts = self.router.rank_candidates(eligible_alts, intent) if eligible_alts else []
        if provider != "ollama":
            ranked_alts.sort(key=lambda item: (0 if item["provider"] == "ollama" else 1))
        return [primary, *ranked_alts[:3]]

    def prepare_stream(
        self,
        primary,
        alternates,
        messages,
        *,
        instruction,
        forbidden,
        allow_cloud,
        preset="",
        workspace_id="default",
        account_id="operator",
        privacy="standard",
        source_refs=(),
        turn_id: str | None = None,
    ) -> PreparedStream:
        """Preflight validation, sticky provenance resolution, and hard pre-stream cloud privacy gate.

        Any pre-stream privacy violation raises ``APIError(403, 'STUDIO_PRIVACY_CLOUD_BLOCKED')``
        BEFORE SSE/NDJSON response headers are ever written!
        """
        start = monotonic()
        keys, all_forbidden, history, msg_turn_refs = self._context(messages, forbidden)
        latest_user = history[-1]["content"]
        tid = turn_id or ("trn_" + uuid4().hex)
        combined_refs = [*normalize_source_refs(source_refs), *msg_turn_refs]

        # Pre-gate check on reused turn_id: inherit existing turn's sticky privacy & ALL its ancestors BEFORE SSE!
        reused_turn_priv = "standard"
        if turn_id and self.provenance is not None:
            existing_turn = self.provenance.get("turn", tid, workspace_id=workspace_id, account_id=account_id)
            if existing_turn is not None:
                reused_turn_priv, _ = self._resolve_lineage(workspace_id, account_id, [{"kind": "turn", "id": tid}])
                reused_turn_priv = merge_sticky_privacy(reused_turn_priv, existing_turn.get("privacy"))
                combined_refs = [*combined_refs, *normalize_source_refs(existing_turn.get("source_refs"))]

        lineage_priv, resolved_refs = self._resolve_lineage(workspace_id, account_id, combined_refs)

        # 0. Full-history + agent instructions + reused turn + full-ancestor sticky provenance BEFORE SSE headers!
        primary_inst = str((primary or {}).get("instructions") or "")
        eff_privacy = evaluate_privacy(
            messages=history,
            instruction=((instruction or "") + "\n" + primary_inst).strip(),
            explicit_label=merge_sticky_privacy(privacy, lineage_priv, reused_turn_priv),
        )

        # Fail-fast pre-stream check when explicit cloud primary is targeted by private/tainted context!
        if primary is not None and is_private_label(eff_privacy) and primary["provider"] != "ollama":
            raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")

        # Screen the entire history before building the reusable prefix.
        folded_history, folded_summary = stable_history(history), ""
        if self.folder is not None:
            folded_history, folded_summary, _ = self.folder.fold(history)
        effective_instruction = instruction or ""
        if folded_summary:
            effective_instruction = (effective_instruction + "\n\n" + folded_summary).strip()

        # 2. Hierarchical Memory Retrieval (strictly workspace/account & privacy isolated)
        include_private_mem = (primary is None) or (primary["provider"] == "ollama") or is_private_label(eff_privacy)
        mem_refs: list[dict] = []
        if self.memory is not None:
            memories = self.memory.retrieve(
                workspace_id, account_id, latest_user,
                top_k=4, include_private=include_private_mem,
            )
            if memories:
                mem_refs = []
                for m in memories:
                    mem_id = f"mem_{m.id}"
                    if self.provenance is not None:
                        self.provenance.register(
                            kind="memory",
                            record_id=mem_id,
                            workspace_id=workspace_id,
                            account_id=account_id,
                            privacy=m.privacy,
                            revision=1,
                            source_refs=list(m.source_refs),
                        )
                    mem_refs.append({"kind": "memory", "id": mem_id})
                mem_lineage_priv, _ = self._resolve_lineage(workspace_id, account_id, mem_refs)
                eff_privacy = evaluate_privacy(
                    messages=history,
                    memories=memories,
                    instruction=(effective_instruction + "\n" + primary_inst).strip(),
                    explicit_label=merge_sticky_privacy(eff_privacy, mem_lineage_priv),
                )
                mem_block = self.memory.format_injection(memories)
                if mem_block:
                    effective_instruction = (effective_instruction + "\n\n" + mem_block).strip()

        all_refs = normalize_source_refs([*resolved_refs, *mem_refs])

        # Re-check primary cloud privacy AFTER memory retrieval & ancestor closure, STILL BEFORE SSE headers!
        if primary is not None and is_private_label(eff_privacy) and primary["provider"] != "ollama":
            raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")

        # 3. Intent Classification + Candidate Selection (raises 403 STUDIO_PRIVACY_CLOUD_BLOCKED if private + no local!)
        intent = classify_intent(folded_history, preset=preset, privacy=eff_privacy)
        cache_scope = f"chat:{preset or 'default'}:{'local' if is_private_label(eff_privacy) or not allow_cloud else 'cloud'}"

        cached_hit = None
        if primary is None and self.memory is not None and len(history) == 1:
            cached_hit = self.memory.cache_lookup(
                workspace_id, account_id, cache_scope, latest_user,
                privacy=eff_privacy, forbidden=all_forbidden, provenance=self.provenance,
            )
            if cached_hit is not None:
                eff_privacy = merge_sticky_privacy(eff_privacy, cached_hit.get("privacy"))
                if is_private_label(eff_privacy) and cached_hit.get("provider") != "ollama":
                    cached_hit = None
                else:
                    all_refs = normalize_source_refs([*all_refs, *cached_hit["source_refs"]])

        candidates = []
        if cached_hit is None:
            candidates = self._select_candidates(
                primary, alternates, keys, intent, allow_cloud=allow_cloud, privacy=eff_privacy,
            )
            # Final pre-stream hard cloud privacy gate across selected candidates & payload BEFORE SSE headers!
            if candidates:
                if is_private_label(eff_privacy):
                    candidates = [c for c in candidates if c["provider"] == "ollama"]
                    if not candidates:
                        raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")
                pre_payload = {
                    "messages": folded_history,
                    "prompt": (effective_instruction + "\n" + primary_inst).strip(),
                }
                for cand in candidates:
                    cand_inst = str(cand.get("instructions") or "")
                    cand_priv = evaluate_privacy(
                        messages=folded_history,
                        instruction=(effective_instruction + "\n" + cand_inst).strip(),
                        explicit_label=eff_privacy,
                    )
                    if is_private_label(cand_priv) and cand["provider"] != "ollama":
                        if primary is not None and cand is candidates[0]:
                            raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")
                        continue
                    enforce_cloud_privacy_gate(cand["provider"], pre_payload, privacy=cand_priv)
                # Drop any secondary cloud candidates whose own instructions mark them local_only
                candidates = [
                    c for c in candidates
                    if c["provider"] == "ollama"
                    or not is_private_label(
                        evaluate_privacy(
                            messages=folded_history,
                            instruction=(effective_instruction + "\n" + str(c.get("instructions") or "")).strip(),
                            explicit_label=eff_privacy,
                        )
                    )
                ]
                if not candidates:
                    raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")
            # Bind workspace/account scope onto candidate dicts for isolated CLI adapters
            candidates = [{**c, "_workspace_id": workspace_id, "_account_id": account_id} for c in candidates]

        eff_privacy = self._register_turn_provenance(
            turn_id=tid,
            workspace_id=workspace_id,
            account_id=account_id,
            privacy=eff_privacy,
            source_refs=all_refs,
        )
        # Final pre-stream invariant: NEVER return a PreparedStream carrying cloud candidates/cache under local_only!
        if is_private_label(eff_privacy):
            if primary is not None and primary["provider"] != "ollama":
                raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")
            if cached_hit is not None and cached_hit.get("provider") != "ollama":
                raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")
            if cached_hit is None:
                candidates = [c for c in candidates if c["provider"] == "ollama"]
                if not candidates:
                    raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")

        return PreparedStream(
            start=start,
            turn_id=tid,
            workspace_id=workspace_id,
            account_id=account_id,
            primary=primary,
            candidates=candidates,
            keys=keys,
            all_forbidden=all_forbidden,
            history=history,
            folded_history=folded_history,
            latest_user=latest_user,
            effective_instruction=effective_instruction,
            eff_privacy=eff_privacy,
            cache_scope=cache_scope,
            source_refs=all_refs,
            cached_hit=cached_hit,
        )

    def _schedule_shadow(self, prepared, winner, content):
        aggregation = getattr(self, "aggregation", None)
        if aggregation is None or is_private_label(prepared.eff_privacy) or prepared.primary is not None:
            return
        from .aggregation_probes import setting
        from .intelligence.contextual_router import Context

        if setting("JJH_AGGREGATION_SHADOW") != "1" or len(prepared.history) != 1:
            return
        channels = {"deepseek", "grok_api", "bailian"}
        source = winner["provider"]
        if source not in channels:
            return
        backup = next((item for item in prepared.candidates if item["provider"] in channels
                       and item["provider"] != source and aggregation.accepts(item["provider"])), None)
        if backup is None:
            return
        latency = winner.get("elapsed_ms") or elapsed_ms(prepared.start)
        quality = min(1.0, len(content.strip()) / 64)

        def replay():
            started = monotonic()
            cancel = CancelToken()
            valid = False
            size = 0
            frames = self._attempt(backup, prepared.folded_history, prepared.keys, prepared.all_forbidden,
                                   prepared.effective_instruction, cancel, started, started + 12,
                                   privacy=prepared.eff_privacy)
            try:
                for frame in frames:
                    if frame["type"] == "delta":
                        size += len(frame["text"].strip())
                    if frame["type"] == "done" and size:
                        valid = True
            except (APIError, OSError, ValueError):
                pass
            finally:
                cancel.set(deadline_s=0.02)
                frames.close()
            aggregation.shadow.record(aggregation.policy, Context(),
                                      (source, latency / 1000, True, quality),
                                      (backup["provider"], monotonic() - started, valid, min(1.0, size / 64)))

        aggregation.schedule_shadow(replay)

    def stream_prepared(self, prepared: PreparedStream, cancel, *, enable_hedge: bool = True):
        """Execute an already preflight-verified PreparedStream."""
        if prepared.cached_hit is not None:
            hit = prepared.cached_hit
            yield {"type": "delta", "text": hit["content"]}
            yield {
                "type": "done",
                "model": hit["model"],
                "provider": hit["provider"],
                "elapsed_ms": elapsed_ms(prepared.start),
                "turn_id": prepared.turn_id,
                "privacy": prepared.eff_privacy,
            }
            return

        collected: list[str] = []
        done_meta: dict | None = None
        for event in self.executor.stream(
            prepared.candidates,
            prepared.folded_history,
            prepared.keys,
            prepared.all_forbidden,
            prepared.effective_instruction,
            cancel,
            start=prepared.start,
            enable_hedge=enable_hedge,
            privacy=prepared.eff_privacy,
        ):
            if event.get("type") == "delta":
                collected.append(event.get("text", ""))
                yield event
            elif event.get("type") == "done":
                full_answer = "".join(collected).strip("\r\n")
                if contains_sensitive_content(full_answer, forbidden=prepared.all_forbidden):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                final_privacy = merge_sticky_privacy(
                    prepared.eff_privacy,
                    evaluate_privacy(document=full_answer, explicit_label=prepared.eff_privacy),
                )
                final_privacy = self._register_turn_provenance(
                    turn_id=prepared.turn_id,
                    workspace_id=prepared.workspace_id,
                    account_id=prepared.account_id,
                    privacy=final_privacy,
                    source_refs=prepared.source_refs,
                    content=full_answer,
                )
                done_meta = {**event, "turn_id": prepared.turn_id, "privacy": final_privacy}
                yield done_meta
                if not is_private_label(final_privacy):
                    self._schedule_shadow(prepared, done_meta, full_answer)
            else:
                yield event

        if done_meta is not None and self.memory is not None and not cancel.is_set():
            full_answer = "".join(collected).strip("\r\n")
            if full_answer.strip() and not contains_sensitive_content(full_answer, forbidden=prepared.all_forbidden):
                turn_refs = normalize_source_refs([*prepared.source_refs, {"kind": "turn", "id": prepared.turn_id}])
                self.memory.extract_and_store_async(
                    prepared.workspace_id, prepared.account_id, prepared.latest_user, full_answer,
                    privacy=done_meta["privacy"], forbidden=prepared.all_forbidden, source_refs=turn_refs,
                )
                if prepared.primary is None and len(prepared.history) == 1 and not done_meta.get("continued"):
                    self.memory.cache_store(
                        prepared.workspace_id, prepared.account_id, prepared.cache_scope,
                        prepared.latest_user, full_answer,
                        provider=done_meta["provider"], model=done_meta["model"],
                        privacy=done_meta["privacy"], forbidden=prepared.all_forbidden,
                        source_refs=turn_refs,
                    )

    def stream(
        self,
        primary,
        alternates,
        messages,
        *,
        instruction,
        forbidden,
        allow_cloud,
        cancel,
        preset="",
        workspace_id="default",
        account_id="operator",
        enable_hedge=True,
        privacy="standard",
        source_refs=(),
        turn_id: str | None = None,
    ):
        prepared = self.prepare_stream(
            primary,
            alternates,
            messages,
            instruction=instruction,
            forbidden=forbidden,
            allow_cloud=allow_cloud,
            preset=preset,
            workspace_id=workspace_id,
            account_id=account_id,
            privacy=privacy,
            source_refs=source_refs,
            turn_id=turn_id,
        )
        yield from self.stream_prepared(prepared, cancel, enable_hedge=enable_hedge)
