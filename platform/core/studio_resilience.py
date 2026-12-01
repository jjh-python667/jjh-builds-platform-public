"""Dynamic P95 hedged execution and mid-stream continuity handoff for Studio streaming."""

from __future__ import annotations

from contextvars import copy_context
from queue import Empty, Queue
from threading import Event, Thread
from time import monotonic

from .egress_causal_gate import EgressObservation, EgressState, TransportFault
from .service import APIError
from .studio_security import CancelToken, contains_sensitive_content, is_private_label
from .studio_stream import elapsed_ms, sanitize_stream_event


RECOVERABLE_CODES = frozenset({
    "AI_CHANNEL_TIMEOUT",
    "AI_CHANNEL_UNAVAILABLE",
    "AI_CHANNEL_RATE_LIMITED",
    "AI_CHANNEL_BAD_RESPONSE",
    "AI_CHANNEL_AUTH_FAILED",
    "STUDIO_KEY_REQUIRED",
    "STUDIO_OLLAMA_OFFLINE",
    "STUDIO_OLLAMA_MODEL_MISSING",
})


def is_recoverable(error: APIError) -> bool:
    if isinstance(error, TransportFault) and error.ambiguous:
        return False
    if error.code in ("STUDIO_SECRET_DETECTED", "STUDIO_PRIVACY_CLOUD_BLOCKED"):
        return False
    return error.code.startswith("AI_CHANNEL_") or error.code in RECOVERABLE_CODES


def trim_seam_overlap(already_sent: str, incoming: str, *, max_check: int = 240) -> str:
    """Remove accidental tail/head overlap (including multi-chunk repeated sentences) at continuity seam."""
    if not already_sent or not incoming:
        return incoming
    tail = already_sent[-max_check:]
    stripped = incoming.lstrip(" \t\r\n")
    if not stripped:
        return ""
    # Full suffix repetition check (e.g., backup repeated the exact tail or full already_sent text)
    if already_sent.rstrip().endswith(stripped.rstrip()):
        return ""
    max_len = min(len(tail), len(stripped))
    for k in range(max_len, 4, -1):
        if tail.endswith(stripped[:k]):
            return stripped[k:]
    # Handle repeated trailing sentence/clause even if preceded by punctuation or newline
    tail_lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    if tail_lines:
        last_line = tail_lines[-1]
        if len(last_line) >= 6 and stripped.startswith(last_line):
            return stripped[len(last_line):].lstrip("\r\n")
        for sep in ("。", "！", "？", ". ", "; ", "；"):
            if sep in last_line:
                clause = last_line.rsplit(sep, 1)[-1].strip()
                if len(clause) >= 6 and stripped.startswith(clause):
                    return stripped[len(clause):].lstrip("\r\n")
    return incoming


class _SeamBuffer:
    """Buffers continuation deltas across chunk boundaries before overlap deduplication."""

    def __init__(self, already_sent: str, *, window: int = 180):
        self._sent = already_sent
        self._window = window
        self._buf = ""

    def push(self, chunk: str) -> None:
        if chunk:
            self._buf += chunk

    def raw_buffer(self) -> str:
        return self._buf

    def deduped(self) -> str:
        return trim_seam_overlap(self._sent, self._buf, max_check=max(240, self._window))


def summarize_prefix(sent_text: str, *, tail_chars: int = 360) -> tuple[str, str]:
    """Produce a compact structural summary + exact tail anchor of already-emitted text."""
    text = sent_text.strip()
    if len(text) <= tail_chars + 160:
        return "", text
    head = text[:-tail_chars]
    tail = text[-tail_chars:]
    lines = [ln.strip() for ln in head.splitlines() if ln.strip()]
    key_lines = []
    for ln in lines:
        if ln.startswith(("#", "-", "*", "1.", "2.", "3.", "```", "def ", "class ", "function ")):
            key_lines.append(ln[:140])
        elif len(key_lines) < 3:
            key_lines.append(ln[:140])
        if len(key_lines) >= 6:
            break
    summary = "\n".join(key_lines)[:600]
    return summary, tail


def build_continuation_prompt(
    history: list[dict],
    sent_text: str,
    base_instruction: str,
) -> tuple[list[dict], str]:
    """Package original user intent + safe prefix summary + exact tail anchor for seamless handoff."""
    summary, tail = summarize_prefix(sent_text)
    continuation_directive = (
        "前序输出在中途断开。请严格紧接下方「已输出末尾」无缝续写剩余内容：\n"
        "1. 绝对不要重复已输出的任何文字或标题；\n"
        "2. 保持完全一致的语言风格、代码格式与结构；\n"
        "3. 直接输出后续内容即可。"
    )
    if summary:
        continuation_directive += f"\n\n[已输出前半段要点]\n{summary}"
    continuation_directive += f"\n\n[已输出末尾锚点（请紧接此处继续）]\n{tail}"

    combined_instruction = (base_instruction + "\n\n" + continuation_directive).strip()
    cont_history = list(history)
    cont_history.append({"role": "assistant", "content": sent_text[-2200:]})
    cont_history.append({"role": "user", "content": "请紧接上面的末尾无缝继续输出剩余部分，不要重复已输出内容。"})
    return cont_history, combined_instruction


class HedgedStreamExecutor:
    """Executes streaming attempts with upstream-timed P95 hedging, non-blocking cancel, and screen-first continuity."""

    def __init__(self, router, *, attempt_fn, clock=monotonic, stream_budget_s: float = 75.0):
        self.router = router
        self._attempt = attempt_fn
        self._clock = clock
        self._stream_budget_s = stream_budget_s

    def _call_attempt(self, agent, history, keys, forbidden, instruction, token, start_ts, deadline, privacy):
        try:
            return self._attempt(
                agent, history, keys, forbidden, instruction,
                token, start_ts, deadline, privacy=privacy,
            )
        except TypeError:
            return self._attempt(
                agent, history, keys, forbidden, instruction,
                token, start_ts, deadline,
            )

    def stream(
        self,
        candidates: list[dict],
        history: list[dict],
        keys: dict[str, str],
        forbidden: tuple[str, ...],
        instruction: str,
        cancel: Event | CancelToken,
        *,
        start: float | None = None,
        enable_hedge: bool = True,
        privacy: str = "standard",
    ):
        """Yield Studio NDJSON events with dynamic P95 hedging and screen-before-emit continuity."""
        if not candidates:
            raise APIError(503, "STUDIO_UNAVAILABLE")

        if is_private_label(privacy):
            candidates = [c for c in candidates if c["provider"] == "ollama"]
            if not candidates:
                raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")

        start_ts = self._clock() if start is None else start
        deadline = start_ts + self._stream_budget_s
        sent_text = ""
        launched_in_race: set[int] = set()
        failed: set[int] = set()
        last_error: APIError | None = None

        q: Queue = Queue()
        cancels: dict[int, CancelToken] = {}
        worker_starts: dict[int, float] = {}
        upstream_first_ts: dict[int, float] = {}
        buffered_activities: dict[int, list[dict]] = {}
        active_workers: set[int] = set()
        threads: list[Thread] = []
        egress = {}

        def causal(idx):
            return next((obs for obs in egress.values() if obs.state == EgressState.TRANSPORT_FAULT), egress[idx])

        def launch(idx: int, run_history: list[dict], run_instruction: str) -> None:
            w_token = CancelToken(parent=cancel)
            cancels[idx] = w_token
            worker_starts[idx] = self._clock()
            buffered_activities[idx] = []
            active_workers.add(idx)
            launched_in_race.add(idx)
            observation = egress[idx] = EgressObservation()
            agent = {**candidates[idx], "_egress_observation": observation}

            def _runner():
                gen = None
                try:
                    gen = self._call_attempt(
                        agent, run_history, keys, forbidden, run_instruction,
                        w_token, start_ts, deadline, privacy,
                    )
                    for event in gen:
                        if w_token.is_set() or cancel.is_set():
                            break
                        if event.get("type") == "done" and observation.state == EgressState.UNKNOWN:
                            observation.reached_model()
                        q.put((idx, "event", event))
                    q.put((idx, "end", None))
                except APIError as exc:
                    if not w_token.is_set() and not cancel.is_set():
                        q.put((idx, "error", exc))
                    else:
                        q.put((idx, "end", None))
                except Exception:
                    if not w_token.is_set() and not cancel.is_set():
                        q.put((idx, "error", APIError(502, "AI_CHANNEL_BAD_RESPONSE")))
                    else:
                        q.put((idx, "end", None))
                finally:
                    if gen is not None:
                        try:
                            gen.close()
                        except Exception:
                            pass
                    w_token.set(deadline_s=0.02)

            t = Thread(target=copy_context().run, args=(_runner,), name=f"studio-hedge-{idx}", daemon=True)
            threads.append(t)
            t.start()

        def cancel_all(except_idx: int | None = None, *, deadline_s: float = 0.03) -> None:
            targets = [tok for k, tok in list(cancels.items()) if k != except_idx]
            if not targets:
                return
            per_tok = max(0.005, deadline_s / len(targets))
            for tok in targets:
                tok.set(deadline_s=per_tok)

        winner: int | None = None
        winner_visible_ttft_ms: float | None = None
        winner_upstream_ttft_ms: float | None = None
        winner_chars = 0
        winner_completed = False
        hedged = False
        hedge_at = float("inf")

        try:
            launch(0, history, instruction)
            if enable_hedge and len(candidates) > 1:
                hedge_at = worker_starts[0] + self.router.hedge_delay_seconds(
                    candidates[0]["provider"], candidates[0]["model"]
                )

            while not cancel.is_set() and active_workers:
                now = self._clock()
                if winner is None and not hedged and len(candidates) > 1 and 1 not in launched_in_race and now >= hedge_at:
                    hedged = True
                    launch(1, history, instruction)

                wait_slice = 0.02
                if winner is None and not hedged and hedge_at < float("inf"):
                    wait_slice = max(0.004, min(0.02, hedge_at - now))

                try:
                    idx, kind, payload = q.get(timeout=wait_slice)
                except Empty:
                    continue

                if cancel.is_set():
                    cancel_all(deadline_s=0.025)
                    return

                if winner is not None and idx != winner:
                    if kind in ("end", "error"):
                        active_workers.discard(idx)
                    continue

                agent = candidates[idx]
                if kind == "event":
                    ev_type = payload.get("type")
                    # Internal upstream first-chunk timestamp signal (not emitted to client!)
                    if ev_type == "_upstream_first_chunk":
                        if idx not in upstream_first_ts:
                            upstream_first_ts[idx] = float(payload.get("ts") or self._clock())
                        continue
                    # Screen EVERY upstream event field BEFORE activity buffering, winner selection, or emit!
                    if contains_sensitive_content(payload, forbidden=forbidden):
                        cancel_all(deadline_s=0.025)
                        raise APIError(502, "STUDIO_SECRET_DETECTED")

                    if winner is None:
                        if ev_type == "activity":
                            clean_act = sanitize_stream_event(payload)
                            if idx == 0 and not hedged:
                                yield clean_act
                            else:
                                buffered_activities[idx].append(clean_act)
                            continue
                        if ev_type in ("delta", "done"):
                            winner = idx
                            now_win = self._clock()
                            winner_visible_ttft_ms = max(1.0, (now_win - worker_starts[idx]) * 1000.0)
                            if idx in upstream_first_ts:
                                winner_upstream_ttft_ms = max(1.0, (upstream_first_ts[idx] - worker_starts[idx]) * 1000.0)
                            else:
                                winner_upstream_ttft_ms = winner_visible_ttft_ms
                            cancel_all(except_idx=winner, deadline_s=0.025)
                            if winner != 0:
                                if 0 in active_workers:
                                    self.router.record_failure(
                                        candidates[0]["provider"], candidates[0]["model"], timeout=True, cooldown_s=15.0,
                                        egress=causal(0), feedback=candidates[0].get("_route_feedback"),
                                    )
                                yield {
                                    "type": "fallback",
                                    "provider": agent["provider"],
                                    "elapsed_ms": elapsed_ms(start_ts),
                                }
                            for act in buffered_activities.get(winner, ()):
                                yield act
                            buffered_activities[winner].clear()

                    if ev_type == "delta":
                        text = payload.get("text", "")
                        candidate_full = sent_text + text
                        if contains_sensitive_content(candidate_full, forbidden=forbidden):
                            cancel_all(deadline_s=0.025)
                            raise APIError(502, "STUDIO_SECRET_DETECTED")
                        sent_text = candidate_full
                        winner_chars += len(text)
                        yield {"type": "delta", "text": text}
                    elif ev_type == "done":
                        if contains_sensitive_content(payload, forbidden=forbidden):
                            cancel_all(deadline_s=0.025)
                            raise APIError(502, "STUDIO_SECRET_DETECTED")
                        winner_completed = True
                        active_workers.discard(idx)
                        total_ms = max(1.0, (self._clock() - worker_starts[idx]) * 1000.0)
                        up_ttft = winner_upstream_ttft_ms or winner_visible_ttft_ms or total_ms
                        vis_ttft = winner_visible_ttft_ms or total_ms
                        self.router.record_success(
                            agent["provider"],
                            agent["model"],
                            ttft_ms=up_ttft,
                            upstream_ttft_ms=up_ttft,
                            visible_ttft_ms=vis_ttft,
                            chars=winner_chars,
                            total_ms=total_ms,
                            first_pass=(idx == 0), egress=causal(idx), feedback=agent.get("_route_feedback"),
                        )
                        yield sanitize_stream_event(payload)
                        return
                    else:
                        if contains_sensitive_content(payload, forbidden=forbidden):
                            cancel_all(deadline_s=0.025)
                            raise APIError(502, "STUDIO_SECRET_DETECTED")
                        yield sanitize_stream_event(payload)

                elif kind == "error":
                    active_workers.discard(idx)
                    failed.add(idx)
                    exc: APIError = payload
                    if not is_recoverable(exc):
                        cancel_all(deadline_s=0.025)
                        raise exc
                    self.router.record_failure(
                        agent["provider"],
                        agent["model"],
                        rate_limited=(exc.code == "AI_CHANNEL_RATE_LIMITED"),
                        timeout=(exc.code == "AI_CHANNEL_TIMEOUT"),
                        egress=causal(idx), feedback=agent.get("_route_feedback"),
                    )
                    last_error = exc

                    if winner is None:
                        if not active_workers:
                            next_idx = next((i for i in range(len(candidates)) if i not in launched_in_race and i not in failed), None)
                            if next_idx is not None:
                                launch(next_idx, history, instruction)
                            else:
                                raise exc
                    else:
                        cancel_all(deadline_s=0.025)
                        break

                elif kind == "end":
                    active_workers.discard(idx)
                    if winner == idx and not winner_completed and not cancel.is_set():
                        failed.add(idx)
                        self.router.record_failure(agent["provider"], agent["model"], egress=causal(idx),
                                                   feedback=agent.get("_route_feedback"))
                        last_error = APIError(502, "AI_CHANNEL_BAD_RESPONSE")
                        cancel_all(deadline_s=0.025)
                        break
        finally:
            cancel_all(deadline_s=0.03)
            # Single global join deadline (<= 40ms total) so cancellation always finishes < 100ms!
            join_deadline = self._clock() + 0.04
            for t in threads:
                rem = join_deadline - self._clock()
                if rem <= 0:
                    break
                t.join(timeout=rem)

        if cancel.is_set() or winner_completed:
            return

        # --- Phase 2: Mid-Stream Seamless Continuity Handoff (Screen-Before-Emit + Valid Terminal State) ---
        remaining = [i for i in range(len(candidates)) if i != winner and i not in failed]
        if not sent_text or not remaining:
            if last_error is not None:
                raise last_error
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")

        for next_idx in remaining:
            if cancel.is_set():
                return
            backup = candidates[next_idx]
            if is_private_label(privacy) and backup["provider"] != "ollama":
                continue
            cont_history, cont_instruction = build_continuation_prompt(history, sent_text, instruction)
            yield {
                "type": "continuity",
                "status": "resuming",
                "provider": backup["provider"],
                "model": backup["model"],
                "elapsed_ms": elapsed_ms(start_ts),
            }
            cont_token = CancelToken(parent=cancel)
            observation = egress[next_idx] = EgressObservation()
            backup = {**backup, "_egress_observation": observation}
            cont_start = self._clock()
            cont_upstream_first_ts: float | None = None
            seam = _SeamBuffer(sent_text)
            buffered_cont_events: list[dict] = []
            trusted_done_event: dict | None = None
            cont_gen = None
            try:
                cont_gen = self._call_attempt(
                    backup, cont_history, keys, forbidden, cont_instruction,
                    cont_token, start_ts, deadline, privacy,
                )
                for event in cont_gen:
                    if cancel.is_set():
                        cont_token.set(deadline_s=0.025)
                        return
                    ev_type = event.get("type")
                    if ev_type == "_upstream_first_chunk":
                        if cont_upstream_first_ts is None:
                            cont_upstream_first_ts = float(event.get("ts") or self._clock())
                        continue
                    if contains_sensitive_content(event, forbidden=forbidden):
                        # Sensitive content hit -> immediate abort, NO retry, NO emit!
                        raise APIError(502, "STUDIO_SECRET_DETECTED")
                    if ev_type == "delta":
                        if cont_upstream_first_ts is None:
                            cont_upstream_first_ts = self._clock()
                        seam.push(event.get("text", ""))
                        # Early screen stitched prefix + raw continuation buffer before emitting ANYTHING!
                        stitched_so_far = sent_text + seam.deduped()
                        if contains_sensitive_content(stitched_so_far, forbidden=forbidden) or contains_sensitive_content(
                            sent_text + seam.raw_buffer(), forbidden=forbidden
                        ):
                            raise APIError(502, "STUDIO_SECRET_DETECTED")
                    elif ev_type == "done":
                        trusted_done_event = sanitize_stream_event(event)
                        break
                    elif ev_type == "activity":
                        buffered_cont_events.append(sanitize_stream_event(event))

                # Must receive a trusted terminal `done` event from upstream!
                if trusted_done_event is None:
                    raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")

                deduped_new = seam.deduped()
                stitched_full = sent_text + deduped_new
                # Mandatory screen-before-emit across the COMPLETE stitched output!
                if contains_sensitive_content(stitched_full, forbidden=forbidden) or contains_sensitive_content(
                    sent_text + seam.raw_buffer(), forbidden=forbidden
                ):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")

                # Continuation ONLY counts as done if it produced genuine substantive NEW content!
                if not deduped_new.strip():
                    raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
                if observation.state == EgressState.UNKNOWN:
                    observation.reached_model()

                # Confirmed safe & substantive -> NOW emit downstream!
                for act in buffered_cont_events:
                    yield act
                visible_emit_ts = self._clock()
                sent_text = stitched_full
                yield {"type": "delta", "text": deduped_new}

                total_ms = max(1.0, (self._clock() - cont_start) * 1000.0)
                up_ms = max(1.0, ((cont_upstream_first_ts or visible_emit_ts) - cont_start) * 1000.0)
                vis_ms = max(1.0, (visible_emit_ts - cont_start) * 1000.0)
                self.router.record_success(
                    backup["provider"],
                    backup["model"],
                    ttft_ms=up_ms,
                    upstream_ttft_ms=up_ms,
                    visible_ttft_ms=vis_ms,
                    chars=len(deduped_new),
                    total_ms=total_ms,
                    first_pass=False, egress=causal(next_idx), feedback=backup.get("_route_feedback"),
                )
                yield {**trusted_done_event, "continued": True}
                return
            except APIError as exc:
                # Screen stitched seam buffer BEFORE deciding whether an error is recoverable/retryable!
                if exc.code != "STUDIO_SECRET_DETECTED" and seam.raw_buffer():
                    if contains_sensitive_content(sent_text + seam.raw_buffer(), forbidden=forbidden) or contains_sensitive_content(
                        sent_text + seam.deduped(), forbidden=forbidden
                    ):
                        raise APIError(502, "STUDIO_SECRET_DETECTED") from None
                if not is_recoverable(exc):
                    raise
                failed.add(next_idx)
                self.router.record_failure(
                    backup["provider"], backup["model"],
                    rate_limited=(exc.code == "AI_CHANNEL_RATE_LIMITED"),
                    timeout=(exc.code == "AI_CHANNEL_TIMEOUT"),
                    egress=causal(next_idx), feedback=backup.get("_route_feedback"),
                )
                last_error = exc
            finally:
                cont_token.set(deadline_s=0.025)
                if cont_gen is not None:
                    try:
                        cont_gen.close()
                    except Exception:
                        pass

        if last_error is not None:
            raise last_error
        raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
