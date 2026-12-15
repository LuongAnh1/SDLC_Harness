"""Lưu từng lượt trao đổi có kiểm soát và tạm dừng để owner duyệt theo cấu hình của workflow."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from ..core.errors import HarnessError
from ..storage.runtime import RuntimeStore, utc_now_iso
from .answers import LlmCompletion, final_response_text, parse_first_json_object


class LlmStepReviewRequired(HarnessError):
    """A controlled LLM input or output is waiting for operator review."""

    def __init__(
        self,
        *,
        run_id: str,
        call_id: str,
        exchange_path: str,
        error_code: str = "implementation_plan_step_review_required",
        label: str = "Implementation Plan",
        review_stage: str = "output",
    ):
        super().__init__(
            error_code,
            f"{label} LLM exchange {call_id} requires operator review.",
            run_id=run_id,
        )
        self.progress = {
            "call_id": call_id,
            "exchange_path": exchange_path,
            "review_stage": review_stage,
        }


class ReviewableLlmClient:
    """Persist controlled exchanges and optionally review both sides of a provider call."""

    def __init__(
        self,
        base: Any,
        *,
        store: RuntimeStore,
        run_id: str,
        review: dict[str, object] | None = None,
        call_prefix: str = "implementation-plan",
        execution_dir: str = "implementation_plan_execution",
        error_prefix: str = "implementation_plan",
        label: str = "Implementation Plan",
        start_ordinal: int = 0,
        carry_approved_output_notes: bool = True,
    ):
        self.base = base
        self.settings = getattr(base, "settings", None)
        self.store = store
        self.run_id = run_id
        self.review = dict(review or {})
        self.review_input = bool(self.review.get("review_input"))
        self.review_output = bool(self.review.get("review_output", True))
        self.call_prefix = call_prefix
        self.error_prefix = error_prefix
        self.label = label
        self.carry_approved_output_notes = carry_approved_output_notes
        self.cursor = max(0, start_ordinal)
        self.last_replay_kind = ""
        self.root = store.run_dir(run_id) / execution_dir
        self.session_path = self.root / "step_review_session_v1.json"

    def complete(self, *, system: str, prompt: str) -> str:
        return self._complete(system=system, prompt=prompt, with_metadata=False, request_options={})

    def complete_with_metadata(
        self,
        *,
        system: str,
        prompt: str,
        **request_options: object,
    ) -> LlmCompletion:
        request_options = _normalized_request_options(request_options)
        result = self._complete(
            system=system,
            prompt=prompt,
            with_metadata=True,
            request_options=request_options,
        )
        if not isinstance(result, LlmCompletion):
            raise TypeError("Reviewable metadata completion did not return LlmCompletion.")
        return result

    def supersede_existing_exchanges(self, *, reason: str) -> bool:
        """Invalidate replayable exchanges while preserving the review audit trail."""

        session = self._read_session()
        calls = [item for item in session.get("calls", []) if isinstance(item, dict)]
        replayable_statuses = {
            "prepared",
            "input_pending",
            "input_approved",
            "pending",
            "approved",
            "completed",
        }
        changed = False
        for call in calls:
            previous_status = str(call.get("status") or "")
            if previous_status not in replayable_statuses:
                continue
            call["status"] = "superseded"
            call["superseded_from_status"] = previous_status
            call["superseded_at"] = utc_now_iso()
            call["superseded_reason"] = reason
            call_id = str(call.get("call_id") or "")
            if call_id:
                _write_json(self.root / f"exchange_{call_id}.json", call)
            changed = True
        if changed:
            self._write_session({**session, "calls": calls})
        return changed

    def _complete(
        self,
        *,
        system: str,
        prompt: str,
        with_metadata: bool,
        request_options: dict[str, object],
    ) -> str | LlmCompletion:
        self.last_replay_kind = ""
        self.cursor += 1
        ordinal = self.cursor
        session = self._read_session()
        calls = [item for item in session.get("calls", []) if isinstance(item, dict)]
        attempts = [item for item in calls if int(item.get("ordinal") or 0) == ordinal]
        latest = attempts[-1] if attempts else None
        target_call = f"{self.call_prefix}-{ordinal:04d}"
        guidance_rows = [
            item
            for item in calls
            if self.carry_approved_output_notes
            and item.get("status") == "approved"
            and item.get("review_note_delivery") == "next_provider_call"
            and (
                item.get("review_note_delivered_to") == target_call
                or (latest is None and not item.get("review_note_delivered_to"))
            )
            and str(item.get("review_note") or "").strip()
        ]
        if guidance_rows:
            prompt = (
                "Operator guidance attached to approved prior responses. Preserve the approved actions and "
                "apply this guidance to the current decision:\n- "
                + "\n- ".join(str(item["review_note"]).strip() for item in guidance_rows)
                + f"\n\n{prompt}"
            )
            if latest is None:
                for item in guidance_rows:
                    item["review_note_delivered_to"] = target_call
                    _write_json(self.root / f"exchange_{item['call_id']}.json", item)
                self._write_session({**session, "calls": calls})
        prompt_hash = _prompt_hash(
            system=system,
            prompt=prompt,
            image_sha256=_image_sha256(request_options),
        )

        # G1.5: an exchange is bound to its input. When the input changed (a Harness fix, a newer upstream
        # artifact), the stored exchange is never replayed or approved: it is superseded and the call is asked
        # again under the same review rules, so a stale output can never answer a new input. A rejection keeps its
        # own path, which already rebuilds the call from the current prompt and carries the owner's note.
        if (
            latest
            and str(latest.get("status") or "") in _INPUT_BOUND_STATUSES
            and _resume_prompt_hash(latest, calls) != prompt_hash
            and not self._rejects(latest)
        ):
            supersedes = _supersede_for_input_change(latest, calls=calls, prompt=prompt, prompt_hash=prompt_hash)
            _write_json(self.root / f"exchange_{latest['call_id']}.json", latest)
            self._write_session({**session, "calls": calls})
            return self._prepare_exchange(
                session=session,
                calls=calls,
                ordinal=ordinal,
                attempt=len(attempts) + 1,
                system=system,
                prompt=prompt,
                prompt_hash=prompt_hash,
                with_metadata=with_metadata,
                request_options=request_options,
                supersedes=supersedes,
            )

        if latest and str(latest.get("status") or "") in {"approved", "completed"}:
            self.last_replay_kind = "approved"
            return _replay_completion(latest, with_metadata=with_metadata)

        if latest and str(latest.get("status") or "") == "input_approved":
            return self._call_provider(
                session=session,
                calls=calls,
                exchange=latest,
                with_metadata=with_metadata,
                request_options=(
                    dict(latest.get("request_options"))
                    if isinstance(latest.get("request_options"), dict)
                    else request_options
                ),
            )

        if latest and str(latest.get("status") or "") == "input_pending":
            return self._resolve_input_pending(
                session=session,
                calls=calls,
                pending=latest,
                system=system,
                prompt=prompt,
                prompt_hash=prompt_hash,
                with_metadata=with_metadata,
                request_options=request_options,
            )

        if latest and str(latest.get("status") or "") == "pending":
            return self._resolve_pending(
                session=session,
                calls=calls,
                pending=latest,
                system=system,
                prompt=prompt,
                prompt_hash=prompt_hash,
                with_metadata=with_metadata,
                request_options=request_options,
            )

        return self._prepare_exchange(
            session=session,
            calls=calls,
            ordinal=ordinal,
            attempt=len(attempts) + 1,
            system=system,
            prompt=prompt,
            prompt_hash=prompt_hash,
            with_metadata=with_metadata,
            request_options=request_options,
        )

    def _resolve_input_pending(
        self,
        *,
        session: dict[str, object],
        calls: list[dict[str, object]],
        pending: dict[str, object],
        system: str,
        prompt: str,
        prompt_hash: str,
        with_metadata: bool,
        request_options: dict[str, object],
    ) -> str | LlmCompletion:
        review_call_id = str(pending.get("input_review_call_id") or "")
        decision = str(self.review.get("decision") or "")
        if str(self.review.get("call_id") or "") != review_call_id or decision not in {"approve", "reject"}:
            self._raise_pending(pending)
        if decision == "approve":
            note = str(self.review.get("note") or "").strip()
            pending["status"] = "input_approved"
            pending["input_review"] = {
                "decision": "approve",
                "note": note,
                "note_delivery": "provider_prompt" if note else "none",
                "reviewed_at": utc_now_iso(),
            }
            if note:
                pending["prompt"] = (
                    "Operator approved this input with guidance. Apply the guidance without expanding the approved "
                    f"scope: {note}\n\n{prompt}"
                )
                pending["prompt_hash"] = _prompt_hash(
                    system=system,
                    prompt=str(pending["prompt"]),
                    image_sha256=_image_sha256(request_options),
                )
            self._write_session({**session, "calls": calls})
            _write_json(self.root / f"exchange_{pending['call_id']}.json", pending)
            return self._call_provider(
                session=session,
                calls=calls,
                exchange=pending,
                with_metadata=with_metadata,
                request_options=(
                    dict(pending.get("request_options"))
                    if isinstance(pending.get("request_options"), dict)
                    else request_options
                ),
            )

        note = str(self.review.get("note") or "").strip()
        if not note:
            raise HarnessError(
                f"{self.error_prefix}_step_review_invalid",
                f"A rejected {self.label} input requires a review note.",
                run_id=self.run_id,
            )
        pending["status"] = "input_rejected"
        pending["input_review"] = {
            "decision": "reject",
            "note": note,
            "reviewed_at": utc_now_iso(),
        }
        if str(pending.get("prompt_hash") or "") != prompt_hash:
            pending["replacement_prompt_hash"] = prompt_hash
        self._write_session({**session, "calls": calls})
        _write_json(self.root / f"exchange_{pending['call_id']}.json", pending)
        amended = (
            "Operator review rejected the previous input. Address this exact feedback before calling the provider: "
            f"{note}\n\n{prompt}"
        )
        return self._prepare_exchange(
            session=session,
            calls=calls,
            ordinal=int(pending.get("ordinal") or 0),
            attempt=int(pending.get("attempt") or 1) + 1,
            system=system,
            prompt=amended,
            prompt_hash=_prompt_hash(
                system=system,
                prompt=amended,
                image_sha256=_image_sha256(request_options),
            ),
            resume_prompt_hash=prompt_hash,
            with_metadata=with_metadata,
            request_options=request_options,
        )

    def _resolve_pending(
        self,
        *,
        session: dict[str, object],
        calls: list[dict[str, object]],
        pending: dict[str, object],
        system: str,
        prompt: str,
        prompt_hash: str,
        with_metadata: bool,
        request_options: dict[str, object],
    ) -> str | LlmCompletion:
        call_id = str(pending.get("call_id") or "")
        decision = str(self.review.get("decision") or "")
        if str(self.review.get("call_id") or "") != call_id or decision not in {"approve", "reject"}:
            self._raise_pending(pending)
        if decision == "approve":
            pending["status"] = "approved"
            note = str(self.review.get("note") or "").strip()
            if note:
                pending["review_note"] = note
                pending["review_note_delivery"] = (
                    "next_provider_call" if self.carry_approved_output_notes else "audit_only"
                )
            pending["reviewed_at"] = utc_now_iso()
            self._write_session({**session, "calls": calls})
            _write_json(self.root / f"exchange_{call_id}.json", pending)
            self.last_replay_kind = "pending_approved"
            return _replay_completion(pending, with_metadata=with_metadata)

        note = str(self.review.get("note") or "").strip()
        if not note:
            raise HarnessError(
                f"{self.error_prefix}_step_review_invalid",
                f"A rejected {self.label} exchange requires a review note.",
                run_id=self.run_id,
            )
        pending["status"] = "rejected"
        pending["review_note"] = note
        pending["reviewed_at"] = utc_now_iso()
        if str(pending.get("prompt_hash") or "") != prompt_hash:
            pending["replacement_prompt_hash"] = prompt_hash
        self._write_session({**session, "calls": calls})
        _write_json(self.root / f"exchange_{call_id}.json", pending)
        amended = (
            "Operator review rejected the previous response. Address this exact feedback: "
            f"{note}\n\n{prompt}"
        )
        return self._prepare_exchange(
            session=session,
            calls=calls,
            ordinal=int(pending.get("ordinal") or 0),
            attempt=int(pending.get("attempt") or 1) + 1,
            system=system,
            prompt=amended,
            prompt_hash=_prompt_hash(
                system=system,
                prompt=amended,
                image_sha256=_image_sha256(request_options),
            ),
            resume_prompt_hash=prompt_hash,
            with_metadata=with_metadata,
            request_options=request_options,
        )

    def _prepare_exchange(
        self,
        *,
        session: dict[str, object],
        calls: list[dict[str, object]],
        ordinal: int,
        attempt: int,
        system: str,
        prompt: str,
        prompt_hash: str,
        resume_prompt_hash: str = "",
        with_metadata: bool = False,
        request_options: dict[str, object] | None = None,
        supersedes: dict[str, object] | None = None,
    ) -> str | LlmCompletion:
        options = dict(request_options or {})
        call_id = f"{self.call_prefix}-{ordinal:04d}-a{attempt:02d}"
        exchange: dict[str, object] = {
            "call_id": call_id,
            "ordinal": ordinal,
            "attempt": attempt,
            "status": "input_pending" if self.review_input else "prepared",
            "created_at": utc_now_iso(),
            "prompt_hash": prompt_hash,
            "resume_prompt_hash": resume_prompt_hash or prompt_hash,
            "system": system,
            "prompt": prompt,
            "raw_completion": "",
            "parsed_output": None,
            "request_options": options,
            "images": list(options.get("images") or []),
            "finish_reason": "",
            "usage": {},
        }
        if supersedes:
            exchange["supersedes"] = supersedes
        if self.review_input:
            exchange["input_review_call_id"] = f"{call_id}-input"
            calls.append(exchange)
            self._write_session({**session, "calls": calls})
            exchange_path = self.root / f"exchange_{call_id}.json"
            _write_json(exchange_path, exchange)
            raise LlmStepReviewRequired(
                run_id=self.run_id,
                call_id=str(exchange["input_review_call_id"]),
                exchange_path=self.store.relative(exchange_path),
                error_code=f"{self.error_prefix}_step_review_required",
                label=self.label,
                review_stage="input",
            )
        return self._call_provider(
            session=session,
            calls=calls,
            exchange=exchange,
            with_metadata=with_metadata,
            request_options=options,
        )

    def _call_provider(
        self,
        *,
        session: dict[str, object],
        calls: list[dict[str, object]],
        exchange: dict[str, object],
        with_metadata: bool,
        request_options: dict[str, object] | None = None,
    ) -> str | LlmCompletion:
        options = dict(request_options or {})
        system = str(exchange.get("system") or "")
        prompt = str(exchange.get("prompt") or "")
        self.last_replay_kind = "provider"
        # A plain-text base client has no metadata; it then answers like `complete` (no finish_reason).
        if with_metadata and callable(getattr(self.base, "complete_with_metadata", None)):
            completion = self.base.complete_with_metadata(system=system, prompt=prompt, **options)
            raw = str(completion.content or "")
            reasoning_content = str(completion.reasoning_content or "")
            finish_reason = str(completion.finish_reason or "")
            usage = dict(completion.usage or {})
        else:
            raw = self.base.complete(system=system, prompt=prompt)
            reasoning_content = ""
            finish_reason = ""
            usage = {}
        exchange.update(
            {
                "status": "pending" if self.review_output else "completed",
                "provider_called_at": utc_now_iso(),
                "raw_completion": raw,
                "reasoning_content": reasoning_content,
                "parsed_output": _parsed_output(raw),
                "request_options": options,
                "finish_reason": finish_reason,
                "usage": usage,
            }
        )
        if exchange not in calls:
            calls.append(exchange)
        self._write_session({**session, "calls": calls})
        exchange_path = self.root / f"exchange_{exchange['call_id']}.json"
        _write_json(exchange_path, exchange)
        if not self.review_output:
            return completion if with_metadata else raw
        raise LlmStepReviewRequired(
            run_id=self.run_id,
            call_id=str(exchange["call_id"]),
            exchange_path=self.store.relative(exchange_path),
            error_code=f"{self.error_prefix}_step_review_required",
            label=self.label,
            review_stage="output",
        )

    def _rejects(self, exchange: dict[str, object]) -> bool:
        """True when this call's review decision rejects `exchange`'s pending input or output."""

        status = str(exchange.get("status") or "")
        reviewed = exchange.get("input_review_call_id") if status == "input_pending" else exchange.get("call_id")
        return (
            status in {"input_pending", "pending"}
            and str(self.review.get("decision") or "") == "reject"
            and str(self.review.get("call_id") or "") == str(reviewed or "")
        )

    def _raise_pending(self, pending: dict[str, object]) -> None:
        review_stage = "input" if str(pending.get("status") or "") == "input_pending" else "output"
        exchange_call_id = str(pending.get("call_id") or "")
        call_id = (
            str(pending.get("input_review_call_id") or exchange_call_id)
            if review_stage == "input"
            else exchange_call_id
        )
        exchange_path = self.root / f"exchange_{exchange_call_id}.json"
        _write_json(exchange_path, pending)
        raise LlmStepReviewRequired(
            run_id=self.run_id,
            call_id=call_id,
            exchange_path=self.store.relative(exchange_path),
            error_code=f"{self.error_prefix}_step_review_required",
            label=self.label,
            review_stage=review_stage,
        )

    def _read_session(self) -> dict[str, object]:
        session_path = _filesystem_path(self.session_path)
        if not session_path.exists():
            return {"schema_version": f"{self.error_prefix}_step_review_v1", "calls": []}
        value = json.loads(session_path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise HarnessError(
                f"{self.error_prefix}_step_review_corrupted",
                "Phase 3 step-review session is not a JSON object.",
                run_id=self.run_id,
            )
        return value

    def _write_session(self, session: dict[str, object]) -> None:
        session["updated_at"] = utc_now_iso()
        _write_json(self.session_path, session)


# Statuses whose stored input still decides what happens next (replay, provider call or a pending review).
_INPUT_BOUND_STATUSES = frozenset({"approved", "completed", "input_approved", "input_pending", "pending"})


def _supersede_for_input_change(
    exchange: dict[str, object],
    *,
    calls: list[dict[str, object]],
    prompt: str,
    prompt_hash: str,
) -> dict[str, object]:
    """Mark `exchange` superseded by a changed input; return what the replacing exchange records about it."""

    stored = str(exchange.get("prompt") or "")
    first_difference = next(
        (index for index, (before, after) in enumerate(zip(stored, prompt)) if before != after),
        min(len(stored), len(prompt)),
    )
    previous_status = str(exchange.get("status") or "")
    previous_hash = _resume_prompt_hash(exchange, calls)
    exchange.update(
        {
            "status": "superseded",
            "superseded_from_status": previous_status,
            "superseded_at": utc_now_iso(),
            "superseded_reason": "input_changed",
            "superseded_by_prompt_hash": prompt_hash,
        }
    )
    return {
        "call_id": str(exchange.get("call_id") or ""),
        "status": previous_status,
        "reason": "input_changed",
        "prompt_hash": previous_hash,
        "previous_length": len(stored),
        "length": len(prompt),
        "first_difference": first_difference,
    }


def _prompt_hash(*, system: str, prompt: str, image_sha256: tuple[str, ...] = ()) -> str:
    payload = f"{system}\0{prompt}"
    if image_sha256:
        payload += "\0images\0" + "\0".join(image_sha256)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _normalized_request_options(options: dict[str, object]) -> dict[str, object]:
    normalized = dict(options)
    raw_images = normalized.get("images")
    if raw_images in (None, (), []):
        normalized.pop("images", None)
        return normalized
    if not isinstance(raw_images, (list, tuple)):
        raise HarnessError("llm_image_invalid", "LLM images must be a list of image references.")
    images: list[dict[str, object]] = []
    for index, raw in enumerate(raw_images, start=1):
        if not isinstance(raw, dict):
            raise HarnessError("llm_image_invalid", f"Image {index} must be an object.")
        label = str(raw.get("label") or "").strip()
        path = str(raw.get("path") or "").strip()
        sha256 = str(raw.get("sha256") or "").strip().lower()
        if not label or not path or len(sha256) != 64 or any(char not in "0123456789abcdef" for char in sha256):
            raise HarnessError("llm_image_invalid", f"Image {index} needs label, path and a SHA-256 digest.")
        try:
            size = _filesystem_path(Path(path)).stat().st_size
        except OSError as exc:
            raise HarnessError("llm_image_invalid", f"Image {label!r} cannot be inspected: {exc}") from exc
        images.append({"label": label, "path": path, "sha256": sha256, "bytes": size})
    normalized["images"] = images
    return normalized


def _image_sha256(options: dict[str, object]) -> tuple[str, ...]:
    images = options.get("images")
    if not isinstance(images, (list, tuple)):
        return ()
    return tuple(str(item.get("sha256") or "") for item in images if isinstance(item, dict))


def _resume_prompt_hash(
    exchange: dict[str, object],
    calls: list[dict[str, object]],
) -> str:
    value = str(exchange.get("resume_prompt_hash") or "")
    if value:
        return value
    ordinal = int(exchange.get("ordinal") or 0)
    attempt = int(exchange.get("attempt") or 0)
    if attempt > 1:
        for previous in reversed(calls):
            if previous is exchange:
                continue
            if int(previous.get("ordinal") or 0) != ordinal:
                continue
            replacement = str(previous.get("replacement_prompt_hash") or "")
            if replacement:
                return replacement
    return str(exchange.get("prompt_hash") or "")


def _parsed_output(raw: str) -> object:
    text = final_response_text(raw)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # A response that starts as JSON but is malformed must not fall through
        # to a valid nested object and misrepresent that object as the output.
        if text.lstrip().startswith("{"):
            return None
        try:
            return parse_first_json_object(text)
        except json.JSONDecodeError:
            return None
    return parsed if isinstance(parsed, dict) else None


def _replay_completion(exchange: dict[str, object], *, with_metadata: bool) -> str | LlmCompletion:
    raw = str(exchange.get("raw_completion") or "")
    if not with_metadata:
        return raw
    usage = exchange.get("usage")
    return LlmCompletion(
        content=raw,
        finish_reason=str(exchange.get("finish_reason") or ""),
        usage=dict(usage) if isinstance(usage, dict) else {},
        reasoning_content=str(exchange.get("reasoning_content") or ""),
    )


def _write_json(path: Path, value: dict[str, object]) -> None:
    _filesystem_path(path.parent).mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    filesystem_temporary = _filesystem_path(temporary)
    filesystem_temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    filesystem_temporary.replace(_filesystem_path(path))


def _filesystem_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    absolute = str(path.absolute())
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)
