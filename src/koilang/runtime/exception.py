from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, List, Optional, Sequence

if TYPE_CHECKING:
    from ..core import Command
    from .runtime import Runtime
    from .source import CallFrameInfo


def _format_stack(stack: Sequence[CallFrameInfo]) -> str:
    return " -> ".join(str(frame) for frame in stack)


class KoiRuntimeError(Exception):
    """Base exception for runtime errors."""

    def __init__(
        self,
        message: str = "",
        *,
        runtime: Optional[Runtime] = None,
        call_stack: Optional[Sequence[CallFrameInfo]] = None,
    ) -> None:
        self.message = message
        self.runtime = runtime
        self.call_stack: List[CallFrameInfo] = list(call_stack) if call_stack else []
        super().__init__(message)

    def with_call_stack(self, call_stack: Sequence[CallFrameInfo]) -> KoiRuntimeError:
        if not self.call_stack and call_stack:
            self.call_stack = list(call_stack)
        return self

    def __str__(self) -> str:
        base = super().__str__()
        if self.call_stack:
            return f"{base} (stack: {_format_stack(self.call_stack)})"
        return base


class KoiRuntimeCommandNotFoundError(KoiRuntimeError):
    """Exception thrown when an unknown command is encountered."""


class KoiSourceError(KoiRuntimeError):
    """Exception thrown when resolving or opening a script source fails."""


class KoiMaxCallDepthError(KoiRuntimeError):
    """Exception thrown when call stack depth exceeds max_call_depth."""

    def __init__(
        self,
        limit: int,
        *,
        runtime: Optional[Runtime] = None,
        call_stack: Optional[Sequence[CallFrameInfo]] = None,
    ) -> None:
        self.limit = limit
        super().__init__(
            f"Max call depth ({limit}) exceeded",
            runtime=runtime,
            call_stack=call_stack,
        )


class KoiLabelNotFoundError(KoiRuntimeError):
    """Exception thrown when a target label cannot be found in a unit."""

    def __init__(
        self,
        label: str,
        source: str,
        *,
        runtime: Optional[Runtime] = None,
        call_stack: Optional[Sequence[CallFrameInfo]] = None,
    ) -> None:
        self.label = label
        self.source = source
        super().__init__(
            f"Label '{label}' not found in '{source}'",
            runtime=runtime,
            call_stack=call_stack,
        )


class KoiCacheRequiredError(KoiRuntimeError):
    """Exception thrown when an operation requires command caching."""


class KoiPositionError(KoiRuntimeError):
    """Exception thrown when a jump or label position is invalid/out of bounds."""


class _ControlFlowSignal(BaseException):
    """Internal control-flow signal.

    Inherits from BaseException rather than Exception so user `except Exception:`
    blocks inside command handlers do not accidentally swallow jumps/calls/returns.
    """

    def __init__(self, *, runtime: Runtime) -> None:
        self.runtime = runtime
        super().__init__()


class JumpSignal(_ControlFlowSignal):
    """Internal signal requesting an in-place frame jump or cross-file switch."""

    def __init__(
        self,
        target: Any,
        *,
        runtime: Runtime,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[Callable[[Command], Optional[str]]] = None,
        allow_eof_pos: bool = False,
    ) -> None:
        self.target = target
        self.position = position
        self.label = label
        self.find_label = find_label
        self.allow_eof_pos = allow_eof_pos
        super().__init__(runtime=runtime)


class CallSignal(_ControlFlowSignal):
    """Internal signal requesting pushing a new call frame."""

    def __init__(
        self,
        target: Any,
        *,
        runtime: Runtime,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[Callable[[Command], Optional[str]]] = None,
    ) -> None:
        self.target = target
        self.position = position
        self.label = label
        self.find_label = find_label
        super().__init__(runtime=runtime)


class ReturnSignal(_ControlFlowSignal):
    """Internal signal requesting popping the current call frame."""

    def __init__(self, *, runtime: Runtime) -> None:
        super().__init__(runtime=runtime)


class YieldSignal(_ControlFlowSignal):
    """Internal signal requesting suspending execution and handing `value` to the caller."""

    def __init__(self, value: Any = None, *, runtime: Runtime) -> None:
        self.value = value
        super().__init__(runtime=runtime)
