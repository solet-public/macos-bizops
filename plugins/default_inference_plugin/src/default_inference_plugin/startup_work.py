"""The inference plugin's background work after startup: availability retry and grammar pre-warm."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.core.prompts.decode.action_schema import (
    _PREWARM_MIN_ITEMS,
    _action_schema,
    _step_narrowed_schema,
)
from ananta.interfaces import InferenceRequest
from ananta.interfaces.inference_errors import InferenceError

if TYPE_CHECKING:
    from .providers.lm_studio_provider import LMStudioProvider

_LM_STUDIO_RETRY_INITIAL_SECONDS = 2.0
_LM_STUDIO_RETRY_MAX_SECONDS = 60.0
# Keep this aligned with the established Qwen completion budget.  The pre-warm
# prompt normally emits a very small schema-valid response, but a reasoning
# capable model can spend its output budget before producing that response.
_GRAMMAR_PREWARM_MAX_TOKENS = 2048
_GRAMMAR_PREWARM_PROMPT = "Return the shortest valid response permitted by the response schema. Use empty strings, empty arrays, and empty objects wherever the schema permits them."


class StartupWork:
    """The two background retries and the warming of the grammars."""

    def __init__(
        self,
        name: str,
        *,
        get_provider: Callable[[], LMStudioProvider | None],
        validate_availability: Callable[[], ActionResult],
        set_ready: Callable[[], None],
        get_logger: Callable[[], logging.Logger],
    ) -> None:
        self._name = name
        self._get_provider = get_provider
        self._validate_availability = validate_availability
        self._set_ready = set_ready
        self._get_logger = get_logger

        # LM Studio is provisioned separately from the platform and can come
        # up after the platform. Keep its retry worker local to this plugin; it is a
        # daemon because this non-LifecycleManaged plugin has no stop hook.
        self._availability_retry_thread: threading.Thread | None = None
        self._availability_retry_lock = threading.Lock()
        self._prewarm_retry_thread: threading.Thread | None = None
        self._prewarm_retry_lock = threading.Lock()

    def start_availability_retry(self) -> None:
        """Start one daemon worker that waits for LM Studio without restart storms."""
        with self._availability_retry_lock:
            if self._availability_retry_thread is not None and self._availability_retry_thread.is_alive():
                return
            retry_thread = threading.Thread(
                target=self._retry_availability_until_ready,
                name=f"{self._name}-availability-retry",
                daemon=True,
            )
            self._availability_retry_thread = retry_thread
            retry_thread.start()

    def start_prewarm_retry(self) -> None:
        """Compile optional grammars off the startup path, retrying failures."""
        with self._prewarm_retry_lock:
            if self._prewarm_retry_thread is not None and self._prewarm_retry_thread.is_alive():
                return
            retry_thread = threading.Thread(
                target=self._retry_prewarm_until_complete,
                name=f"{self._name}-grammar-prewarm",
                daemon=True,
            )
            self._prewarm_retry_thread = retry_thread
            retry_thread.start()

    def _retry_prewarm_until_complete(self) -> None:
        """Retry grammar compilation without withdrawing startup readiness."""
        retry_seconds = _LM_STUDIO_RETRY_INITIAL_SECONDS
        while True:
            try:
                self._prewarm_canonical_grammars()
            except InferenceError as exc:
                self._get_logger().warning("LM Studio pre-warm failed: %s — retrying", exc)
                time.sleep(retry_seconds)
                retry_seconds = min(retry_seconds * 2, _LM_STUDIO_RETRY_MAX_SECONDS)
            else:
                return

    def _retry_availability_until_ready(self) -> None:
        """Retry availability indefinitely with a bounded request rate."""
        retry_seconds = _LM_STUDIO_RETRY_INITIAL_SECONDS
        while True:
            time.sleep(retry_seconds)
            result = self._validate_availability()
            if result.get("action_status") == ActionStatus.COMPLETED.value:
                self._set_ready()
                self._get_logger().info("LM Studio is serving the configured model; inference plugin is ready (grammar pre-warm continues in the background)")
                self.start_prewarm_retry()
                return
            retry_seconds = min(retry_seconds * 2, _LM_STUDIO_RETRY_MAX_SECONDS)

    # Common step-narrowed schema shapes to pre-warm alongside canonical schemas.
    # Each entry is a list of process keys that produces a distinct grammar.
    _PREWARM_NARROWED_SHAPES: tuple[list[str], ...] = (
        ["service_interface::knowledge_service::search"],
        ["plugin::agent_messaging_plugin::post_message"],
        [
            "service_interface::knowledge_service::search",
            "service_interface::thinking_service::upsert_plan",
        ],
        [
            "service_interface::thinking_service::upsert_plan",
            "service_interface::memory_service::recall",
            "plugin::agent_messaging_plugin::post_message",
        ],
    )

    def _prewarm_canonical_grammars(self) -> None:
        """Send throwaway requests to compile schema grammars.

        LM Studio compiles JSON-schema grammars on first encounter.  Each
        unique schema shape produces a distinct grammar (~60-170 s each).
        Pre-warming the common variants at startup shifts that cost out of
        the user's first real interactions.

        Warms both canonical (opening turn) and narrowed (step-execution)
        schema shapes.
        """
        assert self._get_provider() is not None

        # Canonical schemas (opening turn)
        for min_items in _PREWARM_MIN_ITEMS:
            schema = _action_schema(min_items=min_items)
            self._prewarm_one_schema(f"canonical minItems={min_items}", schema)

        # Narrowed schemas (step execution)
        for keys in self._PREWARM_NARROWED_SHAPES:
            schema = _step_narrowed_schema(keys)
            label = " + ".join(k.split("::")[-1] for k in keys)
            self._prewarm_one_schema(f"narrowed [{label}]", schema)

    def _prewarm_one_schema(self, label: str, schema: dict[str, object]) -> None:
        """Send a single throwaway request to compile a grammar."""
        provider = self._get_provider()
        assert provider is not None

        self._get_logger().info("PRE-WARM: compiling grammar for %s …", label)
        start = time.time()

        request = InferenceRequest(
            [{"role": "user", "content": _GRAMMAR_PREWARM_PROMPT}],
            temperature=0.0,
            max_tokens=_GRAMMAR_PREWARM_MAX_TOKENS,
            response_schema=schema,
            context_metadata={"purpose": "grammar_prewarm"},
        )

        try:
            _ = provider.generate_completion(request)
        except InferenceError as exc:
            elapsed = time.time() - start
            self._get_logger().warning(
                "PRE-WARM: %s failed in %.1fs (%s)",
                label,
                elapsed,
                type(exc).__name__,
            )
            raise

        elapsed = time.time() - start
        self._get_logger().info("PRE-WARM: %s compiled in %.1fs", label, elapsed)
