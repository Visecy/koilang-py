from contextvars import Context, ContextVar, copy_context
from typing import IO, TYPE_CHECKING, Any, Callable, List, NoReturn, Optional, Union

from ..core import AstCommand, Command
from ..types import StrPathLike
from .source import CallFrameInfo, SourceId

if TYPE_CHECKING:
    from .runtime import Runtime

SourceInput = Union[StrPathLike, IO[str]]
LabelExtractor = Callable[[Command], Optional[str]]

runtime_ctx = ContextVar[Optional["Runtime"]]("runtime", default=None)
command_ctx = ContextVar[Optional[Command]]("command", default=None)


def current_runtime() -> "Runtime":
    """Retrieve the currently active Runtime in the current execution context."""
    runtime = runtime_ctx.get()
    if runtime is None:
        raise RuntimeError("No runtime found")
    return runtime


def current_command() -> Command:
    """Retrieve the currently executing Command in the current context."""
    command = command_ctx.get()
    if command is None:
        raise RuntimeError("No command found")
    return command


def env_enter(env: Any) -> None:
    current_runtime().env_enter(env)


def env_exit(env: Any = None, recursive: bool = False) -> None:
    current_runtime().env_exit(env, recursive=recursive)


def enable_cache() -> None:
    """Enable command caching in the current runtime."""
    current_runtime().enable_cache()


def disable_cache() -> None:
    """Disable command caching and clear cached data in the current runtime."""
    current_runtime().disable_cache()


def invalidate_source(source_id: SourceId) -> None:
    """Invalidate a cached source in the current runtime."""
    current_runtime().invalidate_source(source_id)


def current_ast() -> Optional[AstCommand]:
    """Return the currently executing spanned AstCommand, if available."""
    return current_runtime().current_ast()


def current_source() -> Optional[SourceId]:
    """Return the logical SourceId of the currently executing frame."""
    return current_runtime().current_source()


def current_position() -> Optional[int]:
    """Return the current command index in the active frame, or None."""
    return current_runtime().current_position()


def get_current_position() -> int:
    """Get the current execution position (requires cache enabled)."""
    return current_runtime().get_current_position()


def call_stack() -> List[CallFrameInfo]:
    """Return a read-only snapshot of the current script call stack."""
    return current_runtime().call_stack()


def register_label(label: str, position: Optional[int] = None) -> None:
    """Register a label at the specified position (default: current)."""
    current_runtime().register_label(label, position)


def call(
    target: Optional[SourceInput] = None,
    *,
    position: Optional[int] = None,
    label: Optional[str] = None,
    find_label: Optional[LabelExtractor] = None,
) -> NoReturn:
    """Push a new call frame onto the stack and execute until EOF or `ret()`."""
    current_runtime().call(target, position=position, label=label, find_label=find_label)


def jump(
    target: Optional[SourceInput] = None,
    *,
    position: Optional[int] = None,
    label: Optional[str] = None,
    find_label: Optional[LabelExtractor] = None,
) -> NoReturn:
    """Move or switch the current execution frame without pushing a return frame."""
    current_runtime().jump(target, position=position, label=label, find_label=find_label)


def ret() -> NoReturn:
    """Return early from the current execution frame."""
    current_runtime().ret()


def yield_execution(value: Any = None) -> NoReturn:
    """Suspend script execution and yield `value` back to the caller."""
    current_runtime().yield_execution(value)


def take_resume_value() -> Any:
    """Consume and return the value passed to `resume_with()` / `.send()`, or None."""
    return current_runtime().take_resume_value()


def jump_to_position(position: int) -> NoReturn:
    """Jump to a specific position in the current unit's cached commands."""
    current_runtime().jump_to_position(position)


def jump_to_label(
    label: str, find_label: Optional[LabelExtractor] = None
) -> NoReturn:
    """Jump to a labeled command in the current unit."""
    current_runtime().jump_to_label(label, find_label=find_label)


def scan_and_jump(strategy: Callable[[Command, int], bool], offset: int = 0) -> NoReturn:
    """Scan ahead in the current unit and jump to the first command matching strategy."""
    current_runtime().scan_and_jump(strategy, offset=offset)


def probe_until(strategy: Callable[[Command, int], bool]) -> None:
    """Scan ahead via the parser to fill the cache without jumping."""
    current_runtime().probe_until(strategy)


def jump_to_matching(
    start: str, end: str, alternative: Optional[str] = None, offset: int = 0
) -> NoReturn:
    """Jump to the matching marker, respecting nesting."""
    current_runtime().jump_to_matching(start, end, alternative, offset=offset)


def wrap_handler(
    runtime: "Runtime",
    cmd: Command,
    handler: Callable[..., Any],
    context: Optional[Context] = None,
) -> Any:
    if not context:
        context = copy_context()

    def inner() -> Any:
        runtime_ctx.set(runtime)
        command_ctx.set(cmd)
        return handler(*cmd.args, **cmd.kwargs)

    return context.run(inner)
