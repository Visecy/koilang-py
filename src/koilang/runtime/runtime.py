from __future__ import annotations

import contextlib
import functools
import inspect
import io
import os
import threading
from dataclasses import dataclass
from typing import (
    IO,
    Any,
    AsyncGenerator,
    Callable,
    Dict,
    Generator,
    List,
    NoReturn,
    Optional,
    Tuple,
    Union,
)

from ..core import AstCommand, Command, Parser
from ..model import ParserConfig, WriterConfig
from ..types import StrPathLike
from .context import command_ctx, runtime_ctx, wrap_handler
from .exception import (
    CallSignal,
    JumpSignal,
    KoiCacheRequiredError,
    KoiLabelNotFoundError,
    KoiMaxCallDepthError,
    KoiPositionError,
    KoiRuntimeCommandNotFoundError,
    KoiRuntimeError,
    KoiSourceError,
    ReturnSignal,
    YieldSignal,
    _ControlFlowSignal,
)
from .executor import Executor
from .source import (
    CallFrameInfo,
    EntryPoint,
    ExecutionSnapshot,
    FileSourceResolver,
    FrameSnapshot,
    SourceId,
    SourceResolver,
    StepOutcome,
    _CallFrame,
    _ScriptUnit,
)
from .writer import Writer

Middleware = Callable[["Runtime", Command, Callable[[Command], Any]], Any]
LabelExtractor = Callable[[Command], Optional[str]]
SourceInput = Union[StrPathLike, IO[str]]

DEFAULT_MAX_CALL_DEPTH = 64

_NO_RESUME_VALUE = object()


class _NamedStringIO(io.StringIO):
    """In-memory text stream carrying a custom display name for diagnostics."""

    def __init__(self, text: str, name: str) -> None:
        super().__init__(text)
        self.name = name


@dataclass
class _SuspendedGenerator:
    """In-progress Python generator or async generator suspended mid-command."""

    gen: Any
    is_async: bool
    cmd: Command
    ast: Optional[AstCommand]


def _unwrap_partial(fn: Any) -> Any:
    while isinstance(fn, functools.partial):
        fn = fn.func
    return fn


def _is_async_callable(fn: Any) -> bool:
    """Check before invocation whether `fn` is a coroutine or async-generator callable."""
    target = _unwrap_partial(fn)
    if inspect.iscoroutinefunction(target) or inspect.isasyncgenfunction(target):
        return True
    if not inspect.isroutine(target):
        call = getattr(target, "__call__", None)
        if call is not None:
            call_target = _unwrap_partial(call)
            if inspect.iscoroutinefunction(call_target) or inspect.isasyncgenfunction(
                call_target
            ):
                return True
    return False


def _close_unawaited(obj: Any) -> None:
    """Best-effort close of a coroutine object to suppress RuntimeWarning."""
    close_fn = getattr(obj, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


class Runtime:
    """The central orchestration layer for single- and multi-file KoiLang execution.

    Splits execution state into per-source units (`_units`) and an explicit
    call-frame stack (`_call_stack`) driven by a shared state machine supporting:
    - synchronous and asynchronous execution (freely mixing sync/async handlers),
    - explicit stepping (`start`/`step`/`run_until_yield`/`resume`/`abort`),
    - command-level `yield_execution()` and Python generator / async-generator handlers,
    - driver-side `iter_yields()` / `aiter_yields()` iterators,
    - lightweight serializable `snapshot()` / `restore()` checkpoints.
    """

    def __init__(
        self,
        middleware: Optional[List[Middleware]] = None,
        config: Optional[ParserConfig] = None,
        *,
        resolver: Optional[SourceResolver] = None,
        label_extractor: Optional[LabelExtractor] = None,
        max_call_depth: int = DEFAULT_MAX_CALL_DEPTH,
        cache_enabled: bool = False,
    ) -> None:
        self.env_stack: List[Any] = []
        self.middleware: List[Middleware] = middleware or []
        self.parser_config: Optional[ParserConfig] = config
        self._current_command: Optional[Command] = None
        self._current_ast: Optional[AstCommand] = None

        self._resolver: SourceResolver = (
            resolver if resolver is not None else FileSourceResolver()
        )
        self._label_extractor: Optional[LabelExtractor] = label_extractor
        self._max_call_depth: int = max_call_depth
        self._cache_enabled: bool = cache_enabled
        self._next_anon_id: int = 1

        self._units: Dict[SourceId, _ScriptUnit] = {}
        self._call_stack: List[_CallFrame] = []

        self._execution_notify_lock = threading.Lock()
        self._lifecycle_depth: int = 0

        self._session_active: bool = False
        self._suspended: bool = False
        self._resume_value: Any = _NO_RESUME_VALUE
        self._suspended_gen: Optional[_SuspendedGenerator] = None

    def set_resolver(self, resolver: SourceResolver) -> None:
        """Replace the source resolver used for path-based targets."""
        self._resolver = resolver

    def set_label_extractor(self, extractor: Optional[LabelExtractor]) -> None:
        """Configure the default label extractor used for lazy label probing."""
        self._label_extractor = extractor

    def set_max_call_depth(self, depth: int) -> None:
        """Set maximum allowed call depth (0 disables the limit)."""
        self._max_call_depth = depth

    @property
    def max_call_depth(self) -> int:
        return self._max_call_depth

    @property
    def is_running(self) -> bool:
        """Return True if a script execution session is active (running or suspended)."""
        return self._session_active or bool(self._call_stack)

    @property
    def is_suspended(self) -> bool:
        """Return True if execution is currently paused at a yield point."""
        return self._suspended

    # --- Environment stack & lifecycle ---

    def env_enter(self, env: Any) -> None:
        """Push a new environment onto the stack synchronously."""
        self.env_stack.append(env)
        with self._execution_notify_lock:
            if self._lifecycle_depth > 0:
                self._notify_lifecycle("@start", env)

    async def env_enter_async(self, env: Any) -> None:
        """Push a new environment onto the stack, awaiting an async `at_start` if in a session."""
        self.env_stack.append(env)
        should_notify = False
        with self._execution_notify_lock:
            should_notify = self._lifecycle_depth > 0
        if should_notify:
            await self._notify_lifecycle_async("@start", env)

    def env_exit(self, env: Any = None, recursive: bool = False) -> None:
        """Pop the specified environment from the stack synchronously."""
        if recursive:
            if env is None:
                raise ValueError("Recursive exit requires an environment")
            depth = 0
            for e in reversed(self.env_stack):
                if e is env:
                    break
                depth += 1
            for _ in range(depth):
                e_to_pop = self.env_stack[-1]
                with self._execution_notify_lock:
                    if self._lifecycle_depth > 0:
                        self._notify_lifecycle("@end", e_to_pop)
                self.env_stack.pop()
        elif env is not None and self.env_stack[-1] is not env:
            raise ValueError("Environment mismatch during exit")
        else:
            e_to_pop = self.env_stack[-1]
            with self._execution_notify_lock:
                if self._lifecycle_depth > 0:
                    self._notify_lifecycle("@end", e_to_pop)
            self.env_stack.pop()

    async def env_exit_async(self, env: Any = None, recursive: bool = False) -> None:
        """Pop the specified environment from the stack, awaiting async `at_end` if in a session."""
        if recursive:
            if env is None:
                raise ValueError("Recursive exit requires an environment")
            depth = 0
            for e in reversed(self.env_stack):
                if e is env:
                    break
                depth += 1
            for _ in range(depth):
                e_to_pop = self.env_stack[-1]
                with self._execution_notify_lock:
                    should_notify = self._lifecycle_depth > 0
                if should_notify:
                    await self._notify_lifecycle_async("@end", e_to_pop)
                self.env_stack.pop()
        elif env is not None and self.env_stack[-1] is not env:
            raise ValueError("Environment mismatch during exit")
        else:
            e_to_pop = self.env_stack[-1]
            with self._execution_notify_lock:
                should_notify = self._lifecycle_depth > 0
            if should_notify:
                await self._notify_lifecycle_async("@end", e_to_pop)
            self.env_stack.pop()

    def _begin_lifecycle(self) -> None:
        with self._execution_notify_lock:
            is_outer = self._lifecycle_depth == 0
            self._lifecycle_depth += 1
            if is_outer:
                self._notify_lifecycle("@start")

    def _end_lifecycle(self) -> None:
        with self._execution_notify_lock:
            if self._lifecycle_depth == 0:
                return
            self._lifecycle_depth -= 1
            is_outer_end = self._lifecycle_depth == 0
            if is_outer_end:
                self._notify_lifecycle("@end")

    async def _begin_lifecycle_async(self) -> None:
        with self._execution_notify_lock:
            is_outer = self._lifecycle_depth == 0
            self._lifecycle_depth += 1
        if is_outer:
            await self._notify_lifecycle_async("@start")

    async def _end_lifecycle_async(self) -> None:
        with self._execution_notify_lock:
            if self._lifecycle_depth == 0:
                return
            self._lifecycle_depth -= 1
            is_outer_end = self._lifecycle_depth == 0
        if is_outer_end:
            await self._notify_lifecycle_async("@end")

    @contextlib.contextmanager
    def run_session(self) -> Generator[None, None, None]:
        """Group multiple synchronous executions into a single `@start` / `@end` session."""
        self._begin_lifecycle()
        try:
            yield
        finally:
            self._end_lifecycle()

    @contextlib.asynccontextmanager
    async def run_session_async(self) -> AsyncGenerator[None, None]:
        """Group multiple asynchronous executions into a single `@start` / `@end` session."""
        await self._begin_lifecycle_async()
        try:
            yield
        finally:
            await self._end_lifecycle_async()

    # --- Shared state machine helpers ---

    def _clear_execution_state(self) -> None:
        while self._call_stack:
            frame = self._call_stack.pop()
            self._cleanup_unit_if_unused(frame.unit_id)
        self._current_command = None
        self._current_ast = None
        self._suspended = False
        self._resume_value = _NO_RESUME_VALUE

    def _close_suspended_gen_sync(self) -> None:
        sg = self._suspended_gen
        if sg is None:
            return
        self._suspended_gen = None
        if sg.is_async:
            return
        tok_rt = runtime_ctx.set(self)
        tok_cmd = command_ctx.set(sg.cmd)
        prev_cmd = self._current_command
        prev_ast = self._current_ast
        self._current_command = sg.cmd
        self._current_ast = sg.ast
        try:
            sg.gen.close()
        finally:
            self._current_command = prev_cmd
            self._current_ast = prev_ast
            command_ctx.reset(tok_cmd)
            runtime_ctx.reset(tok_rt)

    async def _close_suspended_gen_async(self) -> None:
        sg = self._suspended_gen
        if sg is None:
            return
        self._suspended_gen = None
        tok_rt = runtime_ctx.set(self)
        tok_cmd = command_ctx.set(sg.cmd)
        prev_cmd = self._current_command
        prev_ast = self._current_ast
        self._current_command = sg.cmd
        self._current_ast = sg.ast
        try:
            if sg.is_async:
                await sg.gen.aclose()
            else:
                sg.gen.close()
        finally:
            self._current_command = prev_cmd
            self._current_ast = prev_ast
            command_ctx.reset(tok_cmd)
            runtime_ctx.reset(tok_rt)

    def _finish_session(self) -> None:
        self._close_suspended_gen_sync()
        self._clear_execution_state()
        if self._session_active:
            self._session_active = False
            self._end_lifecycle()

    async def _finish_session_async(self) -> None:
        await self._close_suspended_gen_async()
        self._clear_execution_state()
        if self._session_active:
            self._session_active = False
            await self._end_lifecycle_async()

    def _attach_error_stack(self, err: BaseException) -> None:
        stack = self.call_stack()
        if isinstance(err, KoiRuntimeError):
            err.with_call_stack(stack)
        elif stack:
            try:
                setattr(err, "call_stack", stack)
            except Exception:
                pass

    def _fetch_next_ast(self) -> Optional[AstCommand]:
        """Advance the frame stack to the next AstCommand, popping EOF frames automatically."""
        while self._call_stack:
            top_frame = self._call_stack[-1]
            unit = self._units[top_frame.unit_id]

            if self._cache_enabled and top_frame.next_pos < len(unit.commands):
                exec_pos = top_frame.next_pos
                ast = unit.commands[exec_pos]
            elif unit.parser is not None:
                ast = unit.parser.next_ast()
                if ast is None:
                    unit.eof_reached = True
                    unit.parser = None
                    popped = self._call_stack.pop()
                    self._cleanup_unit_if_unused(popped.unit_id)
                    continue
                if self._cache_enabled:
                    unit.commands.append(ast)
                    exec_pos = len(unit.commands) - 1
                else:
                    exec_pos = top_frame.next_pos
            else:
                popped = self._call_stack.pop()
                self._cleanup_unit_if_unused(popped.unit_id)
                continue

            top_frame.current_pos = exec_pos
            top_frame.next_pos = exec_pos + 1
            top_frame.current_location = ast.location
            self._current_ast = ast
            return ast

        return None

    def _apply_control_flow(self, sig: _ControlFlowSignal) -> StepOutcome:
        if sig.runtime is not self:
            raise KoiRuntimeError(
                "Control flow signal from another runtime",
                runtime=sig.runtime,
                call_stack=self.call_stack(),
            ) from None

        if isinstance(sig, YieldSignal):
            self._suspended = True
            return StepOutcome.yielded(sig.value)

        if isinstance(sig, JumpSignal):
            target_unit_id, target_pos = self._resolve_target_and_entry(
                sig.target,
                sig.entry,
                find_label=sig.find_label,
                allow_eof_pos=sig.allow_eof_pos,
            )
            if sig.target is None:
                self._call_stack[-1].next_pos = target_pos
            else:
                old_frame = self._call_stack.pop()
                self._cleanup_unit_if_unused(old_frame.unit_id)
                self._call_stack.append(
                    _CallFrame(
                        unit_id=target_unit_id,
                        next_pos=target_pos,
                        current_pos=None,
                    )
                )
            return StepOutcome.stepped()

        if isinstance(sig, CallSignal):
            if (
                self._max_call_depth > 0
                and len(self._call_stack) >= self._max_call_depth
            ):
                raise KoiMaxCallDepthError(
                    self._max_call_depth,
                    runtime=self,
                    call_stack=self.call_stack(),
                )
            target_unit_id, target_pos = self._resolve_target_and_entry(
                sig.target,
                sig.entry,
                find_label=sig.find_label,
            )
            self._call_stack.append(
                _CallFrame(
                    unit_id=target_unit_id,
                    next_pos=target_pos,
                    current_pos=None,
                )
            )
            return StepOutcome.stepped()

        if isinstance(sig, ReturnSignal):
            old_frame = self._call_stack.pop()
            self._cleanup_unit_if_unused(old_frame.unit_id)
            return StepOutcome.stepped()

        raise KoiRuntimeError(
            f"Unsupported control flow signal: {type(sig).__name__}",
            runtime=self,
            call_stack=self.call_stack(),
        )

    def _drive_sync_generator(
        self, sg: _SuspendedGenerator, send_value: Any
    ) -> StepOutcome:
        tok_rt = runtime_ctx.set(self)
        tok_cmd = command_ctx.set(sg.cmd)
        prev_cmd = self._current_command
        prev_ast = self._current_ast
        self._current_command = sg.cmd
        self._current_ast = sg.ast
        try:
            yielded = sg.gen.send(send_value)
        except StopIteration:
            self._suspended_gen = None
            return StepOutcome.stepped()
        except _ControlFlowSignal as sig:
            self._suspended_gen = None
            return self._apply_control_flow(sig)
        except BaseException:
            self._suspended_gen = None
            raise
        else:
            self._suspended_gen = sg
            self._suspended = True
            return StepOutcome.yielded(yielded)
        finally:
            self._current_command = prev_cmd
            self._current_ast = prev_ast
            command_ctx.reset(tok_cmd)
            runtime_ctx.reset(tok_rt)

    async def _drive_async_generator(
        self, sg: _SuspendedGenerator, send_value: Any
    ) -> StepOutcome:
        tok_rt = runtime_ctx.set(self)
        tok_cmd = command_ctx.set(sg.cmd)
        prev_cmd = self._current_command
        prev_ast = self._current_ast
        self._current_command = sg.cmd
        self._current_ast = sg.ast
        try:
            yielded = await sg.gen.asend(send_value)
        except StopAsyncIteration:
            self._suspended_gen = None
            return StepOutcome.stepped()
        except _ControlFlowSignal as sig:
            self._suspended_gen = None
            return self._apply_control_flow(sig)
        except BaseException:
            self._suspended_gen = None
            raise
        else:
            self._suspended_gen = sg
            self._suspended = True
            return StepOutcome.yielded(yielded)
        finally:
            self._current_command = prev_cmd
            self._current_ast = prev_ast
            command_ctx.reset(tok_cmd)
            runtime_ctx.reset(tok_rt)

    # --- Stepping & Suspend/Resume API (Sync) ---

    def yield_execution(self, value: Any = None) -> NoReturn:
        """Suspend script execution and return `value` to the caller via `StepOutcome`."""
        raise YieldSignal(value, runtime=self)

    def set_resume_value(self, value: Any) -> None:
        """Store a value to be sent into a suspended generator or read via `take_resume_value()`."""
        self._resume_value = value

    def take_resume_value(self) -> Any:
        """Consume and return the value provided to `resume_with()` / `.send()`, or None."""
        if self._resume_value is _NO_RESUME_VALUE:
            return None
        val = self._resume_value
        self._resume_value = _NO_RESUME_VALUE
        return val

    def _pop_generator_send_value(self) -> Any:
        if self._resume_value is _NO_RESUME_VALUE:
            return None
        val = self._resume_value
        self._resume_value = _NO_RESUME_VALUE
        return val

    def start(
        self,
        source: SourceInput,
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> None:
        """Start a steppable synchronous script execution and fire `@start`."""
        if self._session_active or self._call_stack:
            raise KoiRuntimeError(
                "Execution already in progress; call abort() or use call()/jump() inside handlers",
                runtime=self,
                call_stack=self.call_stack(),
            )

        entry = self._make_entry(position=position, label=label)
        unit_id, start_pos = self._resolve_target_and_entry(
            source, entry, find_label=find_label
        )
        self._call_stack.append(
            _CallFrame(unit_id=unit_id, next_pos=start_pos, current_pos=None)
        )
        self._session_active = True
        self._suspended = False
        self._resume_value = _NO_RESUME_VALUE
        self._suspended_gen = None
        try:
            self._begin_lifecycle()
        except Exception as err:
            self._attach_error_stack(err)
            self._clear_execution_state()
            self._session_active = False
            raise

    def start_str(
        self,
        text: str,
        *,
        name: str = "<string>",
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> None:
        """Start a steppable synchronous execution directly from a script string."""
        self.start(
            _NamedStringIO(text, name),
            position=position,
            label=label,
            find_label=find_label,
        )

    def step(self) -> StepOutcome:
        """Advance an active script by one command (or one generator yield) synchronously."""
        if not self._session_active and not self._call_stack:
            return StepOutcome.finished()

        self._suspended = False

        try:
            if self._suspended_gen is not None:
                sg = self._suspended_gen
                if sg.is_async:
                    raise KoiRuntimeError(
                        "Cannot resume an async generator handler synchronously; use step_async()",
                        runtime=self,
                    )
                send_val = self._pop_generator_send_value()
                return self._drive_sync_generator(sg, send_val)

            ast = self._fetch_next_ast()
            if ast is None:
                self._finish_session()
                return StepOutcome.finished()

            cmd = ast.command
            try:
                res = self._dispatch(cmd)
            except _ControlFlowSignal as sig:
                return self._apply_control_flow(sig)

            if inspect.isgenerator(res):
                sg = _SuspendedGenerator(gen=res, is_async=False, cmd=cmd, ast=ast)
                return self._drive_sync_generator(sg, None)

            return StepOutcome.stepped()
        except Exception as err:
            self._attach_error_stack(err)
            self._finish_session()
            raise

    def run_until_yield(self) -> StepOutcome:
        """Step synchronously until execution yields or finishes."""
        while True:
            outcome = self.step()
            if not outcome.is_stepped:
                return outcome

    def resume(self) -> StepOutcome:
        """Resume a suspended synchronous execution until the next yield or finish."""
        return self.run_until_yield()

    def resume_with(self, value: Any) -> StepOutcome:
        """Send `value` into a suspended generator or resume slot and continue synchronously."""
        self._resume_value = value
        return self.run_until_yield()

    def abort(self) -> None:
        """Cancel any active/suspended execution, close suspended generators, and fire `@end`."""
        self._finish_session()

    # --- Driver-side synchronous generator iterators ---

    def iter_steps(
        self,
        source: SourceInput,
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> Generator[StepOutcome, Any, None]:
        """Iterate over every `StepOutcome` from `source`, supporting `.send(value)` on yields."""
        self.start(source, position=position, label=label, find_label=find_label)
        try:
            while True:
                outcome = self.step()
                sent = yield outcome
                if outcome.is_finished:
                    break
                if outcome.is_yielded:
                    self._resume_value = sent
        finally:
            if self.is_running:
                self.abort()

    def iter_steps_str(
        self,
        text: str,
        *,
        name: str = "<string>",
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> Generator[StepOutcome, Any, None]:
        """Iterate over every `StepOutcome` from a script string."""
        return self.iter_steps(
            _NamedStringIO(text, name),
            position=position,
            label=label,
            find_label=find_label,
        )

    def iter_yields(
        self,
        source: SourceInput,
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> Generator[Any, Any, None]:
        """Iterate over yielded payloads from `source`, supporting bidirectional `.send(value)`."""
        self.start(source, position=position, label=label, find_label=find_label)
        try:
            while True:
                outcome = self.run_until_yield()
                if outcome.is_finished:
                    break
                sent = yield outcome.value
                self._resume_value = sent
        finally:
            if self.is_running:
                self.abort()

    def iter_yields_str(
        self,
        text: str,
        *,
        name: str = "<string>",
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> Generator[Any, Any, None]:
        """Iterate over yielded payloads from a script string."""
        return self.iter_yields(
            _NamedStringIO(text, name),
            position=position,
            label=label,
            find_label=find_label,
        )

    # --- Stepping & Suspend/Resume API (Async) ---

    async def start_async(
        self,
        source: SourceInput,
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> None:
        """Start a steppable asynchronous script execution and await `@start`."""
        if self._session_active or self._call_stack:
            raise KoiRuntimeError(
                "Execution already in progress; call abort_async() or use call()/jump() inside handlers",
                runtime=self,
                call_stack=self.call_stack(),
            )

        entry = self._make_entry(position=position, label=label)
        unit_id, start_pos = self._resolve_target_and_entry(
            source, entry, find_label=find_label
        )
        self._call_stack.append(
            _CallFrame(unit_id=unit_id, next_pos=start_pos, current_pos=None)
        )
        self._session_active = True
        self._suspended = False
        self._resume_value = _NO_RESUME_VALUE
        self._suspended_gen = None
        try:
            await self._begin_lifecycle_async()
        except Exception as err:
            self._attach_error_stack(err)
            self._clear_execution_state()
            self._session_active = False
            raise

    async def start_str_async(
        self,
        text: str,
        *,
        name: str = "<string>",
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> None:
        """Start a steppable asynchronous execution directly from a script string."""
        await self.start_async(
            _NamedStringIO(text, name),
            position=position,
            label=label,
            find_label=find_label,
        )

    async def step_async(self) -> StepOutcome:
        """Advance an active script by one command (or generator yield) asynchronously.

        Freely mixes synchronous handlers, `async def` handlers, sync generators,
        and `async def` generators as well as sync and async middlewares.
        """
        if not self._session_active and not self._call_stack:
            return StepOutcome.finished()

        self._suspended = False

        try:
            if self._suspended_gen is not None:
                sg = self._suspended_gen
                send_val = self._pop_generator_send_value()
                if sg.is_async:
                    return await self._drive_async_generator(sg, send_val)
                return self._drive_sync_generator(sg, send_val)

            ast = self._fetch_next_ast()
            if ast is None:
                await self._finish_session_async()
                return StepOutcome.finished()

            cmd = ast.command
            try:
                res = await self._dispatch_async(cmd)
            except _ControlFlowSignal as sig:
                return self._apply_control_flow(sig)

            if inspect.isasyncgen(res):
                sg = _SuspendedGenerator(gen=res, is_async=True, cmd=cmd, ast=ast)
                return await self._drive_async_generator(sg, None)
            if inspect.isgenerator(res):
                sg = _SuspendedGenerator(gen=res, is_async=False, cmd=cmd, ast=ast)
                return self._drive_sync_generator(sg, None)

            return StepOutcome.stepped()
        except Exception as err:
            self._attach_error_stack(err)
            await self._finish_session_async()
            raise

    async def run_until_yield_async(self) -> StepOutcome:
        """Step asynchronously until execution yields or finishes."""
        while True:
            outcome = await self.step_async()
            if not outcome.is_stepped:
                return outcome

    async def resume_async(self) -> StepOutcome:
        """Resume a suspended asynchronous execution until the next yield or finish."""
        return await self.run_until_yield_async()

    async def resume_with_async(self, value: Any) -> StepOutcome:
        """Send `value` into a suspended generator or resume slot and continue asynchronously."""
        self._resume_value = value
        return await self.run_until_yield_async()

    async def abort_async(self) -> None:
        """Cancel any active/suspended execution asynchronously, closing generators and awaiting `@end`."""
        await self._finish_session_async()

    # --- Driver-side asynchronous generator iterators ---

    async def aiter_steps(
        self,
        source: SourceInput,
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> AsyncGenerator[StepOutcome, Any]:
        """Async-iterate over every `StepOutcome` from `source`, supporting `.asend(value)`."""
        await self.start_async(
            source, position=position, label=label, find_label=find_label
        )
        try:
            while True:
                outcome = await self.step_async()
                sent = yield outcome
                if outcome.is_finished:
                    break
                if outcome.is_yielded:
                    self._resume_value = sent
        finally:
            if self.is_running:
                await self.abort_async()

    def aiter_steps_str(
        self,
        text: str,
        *,
        name: str = "<string>",
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> AsyncGenerator[StepOutcome, Any]:
        """Async-iterate over every `StepOutcome` from a script string."""
        return self.aiter_steps(
            _NamedStringIO(text, name),
            position=position,
            label=label,
            find_label=find_label,
        )

    async def aiter_yields(
        self,
        source: SourceInput,
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> AsyncGenerator[Any, Any]:
        """Async-iterate over yielded payloads from `source`, supporting `.asend(value)`."""
        await self.start_async(
            source, position=position, label=label, find_label=find_label
        )
        try:
            while True:
                outcome = await self.run_until_yield_async()
                if outcome.is_finished:
                    break
                sent = yield outcome.value
                self._resume_value = sent
        finally:
            if self.is_running:
                await self.abort_async()

    def aiter_yields_str(
        self,
        text: str,
        *,
        name: str = "<string>",
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> AsyncGenerator[Any, Any]:
        """Async-iterate over yielded payloads from a script string."""
        return self.aiter_yields(
            _NamedStringIO(text, name),
            position=position,
            label=label,
            find_label=find_label,
        )

    # --- Snapshot & Restore API ---

    def snapshot(self, *, include_current: bool = False) -> ExecutionSnapshot:
        """Capture a serializable snapshot of the current call stack.

        - `include_current=False` (default): resumes at the next command after the current one.
        - `include_current=True`: resumes by re-executing the top frame's current command.
        """
        if self._suspended_gen is not None and not include_current:
            raise KoiRuntimeError(
                "Cannot snapshot while suspended inside a generator handler; "
                "pass include_current=True to restart the current command on restore, "
                "or use yield_execution()",
                runtime=self,
                call_stack=self.call_stack(),
            )

        frames: List[FrameSnapshot] = []
        last_idx = len(self._call_stack) - 1
        for idx, frame in enumerate(self._call_stack):
            unit = self._units.get(frame.unit_id)
            if unit is None:
                raise KoiRuntimeError(
                    "Active script unit missing during snapshot", runtime=self
                )
            logical_id = unit.resolved_id if unit.resolved_id is not None else unit.id
            source_str = logical_id.as_str()
            if source_str is None:
                raise KoiRuntimeError(
                    f"Cannot snapshot execution containing anonymous source '{unit.display_name}'",
                    runtime=self,
                    call_stack=self.call_stack(),
                )
            if include_current and idx == last_idx and frame.current_pos is not None:
                pos = frame.current_pos
            else:
                pos = frame.next_pos
            frames.append(FrameSnapshot(source_id=source_str, next_pos=pos))

        return ExecutionSnapshot(frames=frames)

    def _prepare_restore_frames(self, snapshot: ExecutionSnapshot) -> List[_CallFrame]:
        if self._session_active or self._call_stack:
            raise KoiRuntimeError(
                "Execution already in progress; call abort() before restoring a snapshot",
                runtime=self,
                call_stack=self.call_stack(),
            )

        restored: List[_CallFrame] = []
        for frame_snap in snapshot.frames:
            entry = (
                EntryPoint.start()
                if frame_snap.next_pos == 0
                else EntryPoint.at_position(frame_snap.next_pos)
            )
            try:
                unit_id, pos = self._resolve_target_and_entry(
                    frame_snap.source_id,
                    entry,
                    allow_eof_pos=True,
                )
            except Exception:
                for rf in restored:
                    self._cleanup_unit_if_unused(rf.unit_id)
                raise
            restored.append(
                _CallFrame(unit_id=unit_id, next_pos=pos, current_pos=None)
            )
        return restored

    def restore(self, snapshot: ExecutionSnapshot) -> None:
        """Restore execution state from an `ExecutionSnapshot` for synchronous stepping."""
        frames = self._prepare_restore_frames(snapshot)
        if not frames:
            return
        self._call_stack = frames
        self._session_active = True
        self._suspended = False
        self._resume_value = _NO_RESUME_VALUE
        self._suspended_gen = None
        try:
            self._begin_lifecycle()
        except Exception as err:
            self._attach_error_stack(err)
            self._clear_execution_state()
            self._session_active = False
            raise

    async def restore_async(self, snapshot: ExecutionSnapshot) -> None:
        """Restore execution state from an `ExecutionSnapshot` for asynchronous stepping."""
        frames = self._prepare_restore_frames(snapshot)
        if not frames:
            return
        self._call_stack = frames
        self._session_active = True
        self._suspended = False
        self._resume_value = _NO_RESUME_VALUE
        self._suspended_gen = None
        try:
            await self._begin_lifecycle_async()
        except Exception as err:
            self._attach_error_stack(err)
            self._clear_execution_state()
            self._session_active = False
            raise

    # --- Blocking / full-run execution API (Sync & Async) ---

    def execute_str(
        self,
        text: str,
        *,
        name: str = "<string>",
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> None:
        """Execute KoiLang content directly from a string synchronously."""
        self.execute(
            _NamedStringIO(text, name),
            position=position,
            label=label,
            find_label=find_label,
        )

    def execute(
        self,
        source: SourceInput,
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> None:
        """Execute KoiLang content synchronously until completion."""
        self.start(source, position=position, label=label, find_label=find_label)
        outcome = self.run_until_yield()
        if outcome.is_yielded:
            stack = self.call_stack()
            self.abort()
            raise KoiRuntimeError(
                "Script yielded during execute(); use start()/step()/run_until_yield()/iter_yields() instead",
                runtime=self,
                call_stack=stack,
            )

    async def execute_str_async(
        self,
        text: str,
        *,
        name: str = "<string>",
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> None:
        """Execute KoiLang content directly from a string asynchronously."""
        await self.execute_async(
            _NamedStringIO(text, name),
            position=position,
            label=label,
            find_label=find_label,
        )

    async def execute_async(
        self,
        source: SourceInput,
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> None:
        """Execute KoiLang content asynchronously until completion."""
        await self.start_async(
            source, position=position, label=label, find_label=find_label
        )
        outcome = await self.run_until_yield_async()
        if outcome.is_yielded:
            stack = self.call_stack()
            await self.abort_async()
            raise KoiRuntimeError(
                "Script yielded during execute_async(); use start_async()/step_async()/run_until_yield_async()/aiter_yields() instead",
                runtime=self,
                call_stack=stack,
            )

    def get_executor(self) -> Executor:
        """Create an Executor instance tied to this runtime."""
        return Executor(self)

    def get_writer(
        self,
        target: SourceInput,
        config: Optional[WriterConfig] = None,
    ) -> Writer:
        """Create a Writer instance inheriting command_threshold when config is omitted."""
        if config is None:
            config = WriterConfig()
            if self.parser_config:
                config.command_threshold = self.parser_config.command_threshold

        return Writer(target, config)

    # --- Internal lifecycle & dispatch (Sync & Async) ---

    def _notify_lifecycle(self, name: str, env: Any = None) -> None:
        if env is not None:
            envs = [env]
        elif name == "@end":
            envs = list(reversed(self.env_stack))
        else:
            envs = list(self.env_stack)
        method_name = self._get_method_name(name)
        for e in envs:
            if hasattr(e, method_name):
                self._execute_on_env(e, method_name, Command(name))

    async def _notify_lifecycle_async(self, name: str, env: Any = None) -> None:
        if env is not None:
            envs = [env]
        elif name == "@end":
            envs = list(reversed(self.env_stack))
        else:
            envs = list(self.env_stack)
        method_name = self._get_method_name(name)
        for e in envs:
            if hasattr(e, method_name):
                res = self._call_env_maybe_async(e, method_name, Command(name))
                if inspect.isawaitable(res):
                    await res

    def _dispatch(self, cmd: Command) -> Any:
        """Dispatch command synchronously through middleware chain."""
        if not self.middleware:
            return self._execute_command(cmd)

        def execute_with_middleware(index: int, current_cmd: Command) -> Any:
            if index >= len(self.middleware):
                return self._execute_command(current_cmd)
            mw = self.middleware[index]
            if _is_async_callable(mw):
                raise KoiRuntimeError(
                    f"Async middleware '{getattr(mw, '__name__', repr(mw))}' cannot be executed synchronously; "
                    "use execute_async() / step_async()",
                    runtime=self,
                )
            res = mw(
                self,
                current_cmd,
                lambda c: execute_with_middleware(index + 1, c),
            )
            if inspect.isawaitable(res) or inspect.isasyncgen(res):
                _close_unawaited(res)
                raise KoiRuntimeError(
                    f"Middleware '{getattr(mw, '__name__', repr(mw))}' returned an awaitable in synchronous mode; "
                    "use execute_async() / step_async()",
                    runtime=self,
                )
            return res

        return execute_with_middleware(0, cmd)

    async def _dispatch_async(self, cmd: Command) -> Any:
        """Dispatch command asynchronously through middleware chain, auto-adapting sync & async."""
        res = self._dispatch_maybe_async(0, cmd)
        if inspect.isawaitable(res):
            return await res
        return res

    def _dispatch_maybe_async(self, index: int, current_cmd: Command) -> Any:
        if index >= len(self.middleware):
            return self._execute_command_maybe_async(current_cmd)

        mw = self.middleware[index]
        if _is_async_callable(mw):

            async def _run_async_mw() -> Any:
                async def next_async(c: Command) -> Any:
                    nxt_res = self._dispatch_maybe_async(index + 1, c)
                    if inspect.isawaitable(nxt_res):
                        return await nxt_res
                    return nxt_res

                mw_res = mw(self, current_cmd, next_async)
                if inspect.isawaitable(mw_res):
                    return await mw_res
                return mw_res

            return _run_async_mw()

        return mw(
            self,
            current_cmd,
            lambda c: self._dispatch_maybe_async(index + 1, c),
        )

    def _get_method_name(self, cmd_name: str) -> str:
        if cmd_name.startswith("@"):
            return f"at_{cmd_name[1:]}"
        return f"do_{cmd_name}"

    def _get_command_name(self, method_name: str) -> str:
        if method_name.startswith("at_"):
            return f"@{method_name[3:]}"
        if method_name.startswith("do_"):
            return method_name[3:]
        return method_name

    def _execute_on_env(self, env: Any, method_name: str, cmd: Command) -> Any:
        handler_method = getattr(env, method_name)
        if _is_async_callable(handler_method):
            raise KoiRuntimeError(
                f"Async handler '{method_name}' cannot be executed synchronously; "
                "use execute_async() / step_async()",
                runtime=self,
            )
        res = wrap_handler(self, cmd, handler_method)
        if inspect.isawaitable(res) or inspect.isasyncgen(res):
            _close_unawaited(res)
            raise KoiRuntimeError(
                f"Handler '{method_name}' returned an awaitable in synchronous mode; "
                "use execute_async() / step_async()",
                runtime=self,
            )
        return res

    def _call_env_maybe_async(self, env: Any, method_name: str, cmd: Command) -> Any:
        handler_method = getattr(env, method_name)
        if inspect.isasyncgenfunction(_unwrap_partial(handler_method)):
            return handler_method(*cmd.args, **cmd.kwargs)
        if inspect.isgeneratorfunction(_unwrap_partial(handler_method)):
            return handler_method(*cmd.args, **cmd.kwargs)

        if _is_async_callable(handler_method):

            async def _run_async_handler() -> Any:
                tok_rt = runtime_ctx.set(self)
                tok_cmd = command_ctx.set(cmd)
                prev_cmd = self._current_command
                self._current_command = cmd
                try:
                    coro = handler_method(*cmd.args, **cmd.kwargs)
                    if inspect.isawaitable(coro):
                        return await coro
                    return coro
                finally:
                    self._current_command = prev_cmd
                    command_ctx.reset(tok_cmd)
                    runtime_ctx.reset(tok_rt)

            return _run_async_handler()

        res = wrap_handler(self, cmd, handler_method)
        if inspect.isawaitable(res):

            async def _await_dynamic(awaitable: Any) -> Any:
                tok_rt = runtime_ctx.set(self)
                tok_cmd = command_ctx.set(cmd)
                prev_cmd = self._current_command
                self._current_command = cmd
                try:
                    return await awaitable
                finally:
                    self._current_command = prev_cmd
                    command_ctx.reset(tok_cmd)
                    runtime_ctx.reset(tok_rt)

            return _await_dynamic(res)
        return res

    def _execute_command(self, cmd: Command) -> Any:
        prev_cmd = self._current_command
        self._current_command = cmd
        try:
            method_name = self._get_method_name(cmd.name)
            for env in reversed(self.env_stack):
                if hasattr(env, method_name):
                    return self._execute_on_env(env, method_name, cmd)
            if cmd.name != "@annotation":
                raise KoiRuntimeCommandNotFoundError(
                    f"Command '{cmd.name}' not found", runtime=self
                )
        finally:
            self._current_command = prev_cmd

    def _execute_command_maybe_async(self, cmd: Command) -> Any:
        method_name = self._get_method_name(cmd.name)
        for env in reversed(self.env_stack):
            if hasattr(env, method_name):
                prev_cmd = self._current_command
                self._current_command = cmd
                try:
                    return self._call_env_maybe_async(env, method_name, cmd)
                finally:
                    self._current_command = prev_cmd
        if cmd.name != "@annotation":
            raise KoiRuntimeCommandNotFoundError(
                f"Command '{cmd.name}' not found", runtime=self
            )
        return None

    # --- Internal source / unit management ---

    def _alloc_anonymous_id(self) -> SourceId:
        ident = self._next_anon_id
        self._next_anon_id += 1
        return SourceId.anonymous(ident)

    def _cleanup_unit_if_unused(self, unit_id: SourceId) -> None:
        if any(f.unit_id == unit_id for f in self._call_stack):
            return
        unit = self._units.get(unit_id)
        if unit is not None and not unit.persistent:
            del self._units[unit_id]

    @staticmethod
    def _make_entry(
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
    ) -> EntryPoint:
        if position is not None and label is not None:
            raise ValueError("Cannot specify both 'position' and 'label'")
        if position is not None:
            return EntryPoint.at_position(position)
        if label is not None:
            return EntryPoint.at_label(label)
        return EntryPoint.start()

    def _fill_unit_cache_to(self, unit: _ScriptUnit, target_pos: int) -> None:
        while len(unit.commands) <= target_pos:
            if unit.parser is None:
                unit.eof_reached = True
                break
            ast = unit.parser.next_ast()
            if ast is None:
                unit.eof_reached = True
                unit.parser = None
                break
            unit.commands.append(ast)

    def _resolve_entry_on_unit(
        self,
        unit: _ScriptUnit,
        entry: EntryPoint,
        *,
        find_label: Optional[LabelExtractor] = None,
        allow_eof_pos: bool = False,
    ) -> int:
        if entry.kind == "start":
            return 0

        if entry.kind == "position":
            if not self._cache_enabled:
                raise KoiCacheRequiredError(
                    "Cache must be enabled for position jumps", runtime=self
                )
            assert entry.position is not None
            pos = entry.position
            if pos < 0:
                raise KoiPositionError(
                    f"Position must be non-negative, got {pos}", runtime=self
                )
            self._fill_unit_cache_to(unit, pos)
            valid = pos < len(unit.commands) or (
                allow_eof_pos and unit.eof_reached and pos == len(unit.commands)
            )
            if not valid:
                raise KoiPositionError(
                    f"Position {pos} not available (len={len(unit.commands)})",
                    runtime=self,
                )
            return pos

        if entry.kind == "label":
            if not self._cache_enabled:
                raise KoiCacheRequiredError(
                    "Cache must be enabled for label jumps", runtime=self
                )
            assert entry.label is not None
            target_label = entry.label
            if target_label in unit.labels:
                return unit.labels[target_label]

            extractor = find_label if find_label is not None else self._label_extractor
            if extractor is not None:
                while unit.labels_scanned_up_to < len(unit.commands):
                    idx = unit.labels_scanned_up_to
                    unit.labels_scanned_up_to += 1
                    found = extractor(unit.commands[idx].command)
                    if found:
                        unit.labels.setdefault(found, idx)
                        if found == target_label:
                            return idx

                while unit.parser is not None:
                    ast = unit.parser.next_ast()
                    if ast is None:
                        unit.eof_reached = True
                        unit.parser = None
                        break
                    idx = len(unit.commands)
                    unit.commands.append(ast)
                    unit.labels_scanned_up_to = idx + 1
                    found = extractor(ast.command)
                    if found:
                        unit.labels.setdefault(found, idx)
                        if found == target_label:
                            return idx

            raise KoiLabelNotFoundError(target_label, unit.display_name, runtime=self)

        raise KoiRuntimeError(f"Unknown entry point kind: {entry.kind}", runtime=self)

    def _resolve_target_and_entry(
        self,
        target: Optional[SourceInput],
        entry: EntryPoint,
        *,
        find_label: Optional[LabelExtractor] = None,
        allow_eof_pos: bool = False,
    ) -> Tuple[SourceId, int]:
        if entry.kind != "start" and not self._cache_enabled:
            raise KoiCacheRequiredError(
                f"Cache must be enabled for {entry.kind} entry", runtime=self
            )

        newly_created = False
        if target is None:
            if not self._call_stack:
                raise KoiRuntimeError(
                    "No active source for current target", runtime=self
                )
            unit_id = self._call_stack[-1].unit_id
        elif isinstance(target, (str, os.PathLike)):
            target_str = os.fspath(target)
            current_logical = self.current_source()
            try:
                resolved_id = self._resolver.resolve_id(target_str, current_logical)
            except KoiSourceError:
                raise
            except Exception as exc:
                raise KoiSourceError(
                    f"Failed to resolve source '{target_str}': {exc}", runtime=self
                ) from exc

            if self._cache_enabled and resolved_id in self._units:
                unit_id = resolved_id
            else:
                try:
                    opened = self._resolver.open(resolved_id)
                except KoiSourceError:
                    raise
                except Exception as exc:
                    raise KoiSourceError(
                        f"Failed to open source '{resolved_id}': {exc}", runtime=self
                    ) from exc

                try:
                    parser = Parser(opened, config=self.parser_config)
                except Exception as exc:
                    raise KoiSourceError(
                        f"Failed to parse source '{resolved_id}': {exc}", runtime=self
                    ) from exc

                display_name = resolved_id.as_str() or str(resolved_id)
                if self._cache_enabled:
                    unit_key = resolved_id
                    persistent = True
                else:
                    unit_key = self._alloc_anonymous_id()
                    persistent = False

                self._units[unit_key] = _ScriptUnit(
                    id=unit_key,
                    resolved_id=resolved_id,
                    display_name=display_name,
                    parser=parser,
                    persistent=persistent,
                )
                unit_id = unit_key
                newly_created = True
        else:
            display_name = str(getattr(target, "name", "<string>"))
            try:
                parser = Parser(target, config=self.parser_config)
            except Exception as exc:
                raise KoiSourceError(
                    f"Failed to open direct source '{display_name}': {exc}",
                    runtime=self,
                ) from exc
            unit_key = self._alloc_anonymous_id()
            self._units[unit_key] = _ScriptUnit(
                id=unit_key,
                resolved_id=None,
                display_name=display_name,
                parser=parser,
                persistent=False,
            )
            unit_id = unit_key
            newly_created = True

        try:
            pos = self._resolve_entry_on_unit(
                self._units[unit_id],
                entry,
                find_label=find_label,
                allow_eof_pos=allow_eof_pos,
            )
            return unit_id, pos
        except Exception:
            if newly_created:
                self._cleanup_unit_if_unused(unit_id)
            raise

    # --- Public cache, inspection & control-flow API ---

    def enable_cache(self) -> None:
        """Enable command caching."""
        self._cache_enabled = True

    def disable_cache(self) -> None:
        """Disable caching, clear cached commands/labels, and drop inactive cached units."""
        self._cache_enabled = False
        active_ids = {f.unit_id for f in self._call_stack}
        for uid in list(self._units.keys()):
            if uid not in active_ids:
                del self._units[uid]
        for unit in self._units.values():
            unit.commands.clear()
            unit.labels.clear()
            unit.labels_scanned_up_to = 0
            unit.persistent = False

    def is_cache_enabled(self) -> bool:
        """Check if caching is enabled."""
        return self._cache_enabled

    def invalidate_source(self, source_id: SourceId) -> None:
        """Invalidate a cached source so the next load re-opens it via the resolver."""
        is_active = any(f.unit_id == source_id for f in self._call_stack)
        if not is_active:
            self._units.pop(source_id, None)
            return
        unit = self._units.pop(source_id, None)
        if unit is not None:
            anon_id = self._alloc_anonymous_id()
            unit.id = anon_id
            unit.persistent = False
            for frame in self._call_stack:
                if frame.unit_id == source_id:
                    frame.unit_id = anon_id
            self._units[anon_id] = unit

    def current_source(self) -> Optional[SourceId]:
        """Return the logical SourceId of the top call frame, or None if idle."""
        if not self._call_stack:
            return None
        unit = self._units.get(self._call_stack[-1].unit_id)
        if unit is None:
            return None
        return unit.resolved_id if unit.resolved_id is not None else unit.id

    def current_position(self) -> Optional[int]:
        """Return the current command index in the top frame, or None if idle."""
        if not self._call_stack:
            return None
        return self._call_stack[-1].current_pos

    def get_current_position(self) -> int:
        """Get the current execution position (requires cache enabled)."""
        if not self._cache_enabled:
            raise KoiCacheRequiredError(
                "Cache must be enabled to get position", runtime=self
            )
        pos = self.current_position()
        if pos is None:
            raise KoiRuntimeError("No active command execution", runtime=self)
        return pos

    def current_ast(self) -> Optional[AstCommand]:
        """Return the currently executing spanned AstCommand, if available."""
        return self._current_ast

    def call_stack(self) -> List[CallFrameInfo]:
        """Return a read-only snapshot of the current script call stack."""
        result: List[CallFrameInfo] = []
        for frame in self._call_stack:
            unit = self._units.get(frame.unit_id)
            if unit is not None:
                logical_id = (
                    unit.resolved_id if unit.resolved_id is not None else unit.id
                )
                result.append(
                    CallFrameInfo(
                        source_id=logical_id,
                        display_name=unit.display_name,
                        position=frame.current_pos,
                        location=frame.current_location,
                    )
                )
        return result

    def register_label(self, label: str, position: Optional[int] = None) -> None:
        """Register a label in the current frame's script unit."""
        if not self._cache_enabled:
            raise KoiCacheRequiredError(
                "Cache must be enabled to register labels", runtime=self
            )
        if not self._call_stack:
            raise KoiRuntimeError(
                "No active call frame to register label", runtime=self
            )
        frame = self._call_stack[-1]
        unit = self._units[frame.unit_id]
        pos = position if position is not None else frame.current_pos
        if pos is None or pos < 0 or pos >= len(unit.commands):
            raise KoiPositionError(
                f"Invalid position {pos} for label '{label}'", runtime=self
            )
        if label in unit.labels:
            if unit.labels[label] == pos:
                return
            raise ValueError(
                f"Label '{label}' already registered at position {unit.labels[label]}"
            )
        unit.labels[label] = pos

    def call(
        self,
        target: Optional[SourceInput] = None,
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> NoReturn:
        """Push a new frame onto the call stack and execute it until EOF or `ret()`."""
        entry = self._make_entry(position=position, label=label)
        if entry.kind != "start" and not self._cache_enabled:
            raise KoiCacheRequiredError(
                f"Cache must be enabled for call to {entry.kind}", runtime=self
            )
        raise CallSignal(target, entry, runtime=self, find_label=find_label)

    def jump(
        self,
        target: Optional[SourceInput] = None,
        *,
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> NoReturn:
        """Move or switch the current frame to `target` without pushing a return frame."""
        entry = self._make_entry(position=position, label=label)
        if entry.kind != "start" and not self._cache_enabled:
            raise KoiCacheRequiredError(
                f"Cache must be enabled for jump to {entry.kind}", runtime=self
            )
        raise JumpSignal(target, entry, runtime=self, find_label=find_label)

    def ret(self) -> NoReturn:
        """Return early from the current execution frame."""
        raise ReturnSignal(runtime=self)

    def jump_to_position(self, position: int) -> NoReturn:
        """Jump to a specific command position in the current unit."""
        self.jump(None, position=position)

    def jump_to_label(
        self,
        label: str,
        find_label: Optional[LabelExtractor] = None,
    ) -> NoReturn:
        """Jump to a labeled command in the current unit."""
        self.jump(None, label=label, find_label=find_label)

    def scan_and_jump(
        self, strategy: Callable[[Command, int], bool], offset: int = 0
    ) -> NoReturn:
        """Scan ahead in the current unit and jump to the first command matching strategy."""
        if not self._cache_enabled:
            raise KoiCacheRequiredError(
                "Cache must be enabled for scanning", runtime=self
            )
        if not self._call_stack:
            raise KoiRuntimeError("No active call frame for scanning", runtime=self)

        frame = self._call_stack[-1]
        unit = self._units[frame.unit_id]
        pos = (
            (frame.current_pos + 1)
            if frame.current_pos is not None
            else frame.next_pos
        )

        while True:
            if pos < len(unit.commands):
                cmd = unit.commands[pos].command
            else:
                if unit.parser is None:
                    unit.eof_reached = True
                    raise KoiRuntimeError(
                        "Jump target not found before end of input", runtime=self
                    )
                ast = unit.parser.next_ast()
                if ast is None:
                    unit.eof_reached = True
                    unit.parser = None
                    raise KoiRuntimeError(
                        "Jump target not found before end of input", runtime=self
                    )
                unit.commands.append(ast)
                cmd = ast.command

            if strategy(cmd, pos):
                target_pos = pos + offset
                if target_pos < 0:
                    raise KoiPositionError(
                        f"Jump target position {target_pos} cannot be negative",
                        runtime=self,
                    )
                raise JumpSignal(
                    None,
                    EntryPoint.at_position(target_pos),
                    runtime=self,
                    allow_eof_pos=(offset > 0),
                )

            pos += 1

    def probe_until(self, strategy: Callable[[Command, int], bool]) -> None:
        """Scan ahead in the current unit to fill cache until strategy returns True."""
        if not self._cache_enabled:
            raise KoiCacheRequiredError(
                "Cache must be enabled for probing", runtime=self
            )
        if not self._call_stack:
            return

        frame = self._call_stack[-1]
        unit = self._units[frame.unit_id]
        pos = (frame.current_pos + 1) if frame.current_pos is not None else 0

        while True:
            if pos < len(unit.commands):
                cmd = unit.commands[pos].command
            else:
                if unit.parser is None:
                    unit.eof_reached = True
                    return
                ast = unit.parser.next_ast()
                if ast is None:
                    unit.eof_reached = True
                    unit.parser = None
                    return
                unit.commands.append(ast)
                cmd = ast.command

            if strategy(cmd, pos):
                return

            pos += 1

    def jump_to_matching(
        self,
        start: str,
        end: str,
        alternative: Optional[str] = None,
        offset: int = 0,
    ) -> NoReturn:
        """Jump to the matching 'end' or 'alternative' marker, respecting nesting."""
        depth = 1

        def strategy(cmd: Command, pos: int) -> bool:
            nonlocal depth
            if cmd.name == start:
                depth += 1
            elif cmd.name == end:
                depth -= 1
                if depth == 0:
                    return True
            elif depth == 1 and alternative and cmd.name == alternative:
                return True
            return False

        self.scan_and_jump(strategy, offset=offset)
