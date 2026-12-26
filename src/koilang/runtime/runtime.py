from __future__ import annotations

import contextlib
import io
import os
import threading
from typing import (
    IO,
    Any,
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
from .context import wrap_handler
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
    _ControlFlowSignal,
)
from .executor import Executor
from .source import (
    CallFrameInfo,
    EntryPoint,
    FileSourceResolver,
    SourceId,
    SourceResolver,
    _CallFrame,
    _ScriptUnit,
)
from .writer import Writer

Middleware = Callable[["Runtime", Command, Callable[[Command], Any]], Any]
LabelExtractor = Callable[[Command], Optional[str]]
SourceInput = Union[StrPathLike, IO[str]]

DEFAULT_MAX_CALL_DEPTH = 64


class _NamedStringIO(io.StringIO):
    """In-memory text stream carrying a custom display name for diagnostics."""

    def __init__(self, text: str, name: str) -> None:
        super().__init__(text)
        self.name = name


class Runtime:
    """The central orchestration layer for single- and multi-file KoiLang execution.

    Splits execution state into per-source units (`_units`) and an explicit
    call-frame stack (`_call_stack`) driven by a single-level trampoline loop.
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

        self._resolver: SourceResolver = resolver if resolver is not None else FileSourceResolver()
        self._label_extractor: Optional[LabelExtractor] = label_extractor
        self._max_call_depth: int = max_call_depth
        self._cache_enabled: bool = cache_enabled
        self._next_anon_id: int = 1

        self._units: Dict[SourceId, _ScriptUnit] = {}
        self._call_stack: List[_CallFrame] = []

        self._execution_notify_lock = threading.Lock()
        self._lifecycle_depth: int = 0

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

    def env_enter(self, env: Any) -> None:
        """Push a new environment onto the stack."""
        self.env_stack.append(env)
        with self._execution_notify_lock:
            if self._lifecycle_depth > 0:
                self._notify_lifecycle("@start", env)

    def env_exit(self, env: Any = None, recursive: bool = False) -> None:
        """Pop the specified environment from the stack."""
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

    @contextlib.contextmanager
    def run_session(self) -> Generator[None, None, None]:
        """Group multiple executions into a single `@start` / `@end` lifecycle session."""
        with self._execution_notify_lock:
            is_outer = self._lifecycle_depth == 0
            self._lifecycle_depth += 1
            if is_outer:
                self._notify_lifecycle("@start")

        try:
            yield
        finally:
            with self._execution_notify_lock:
                self._lifecycle_depth -= 1
                is_outer_end = self._lifecycle_depth == 0
                if is_outer_end:
                    self._notify_lifecycle("@end")

    def execute_str(
        self,
        text: str,
        *,
        name: str = "<string>",
        position: Optional[int] = None,
        label: Optional[str] = None,
        find_label: Optional[LabelExtractor] = None,
    ) -> None:
        """Execute KoiLang content directly from a string without manually wrapping StringIO."""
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
        """Execute KoiLang content from a path or file-like object via the trampoline loop."""
        if self._call_stack:
            raise KoiRuntimeError(
                "Execution already in progress; use call() or jump() inside handlers",
                runtime=self,
                call_stack=self.call_stack(),
            )

        entry = self._make_entry(position=position, label=label)
        with self.run_session():
            try:
                unit_id, start_pos = self._resolve_target_and_entry(
                    source, entry, find_label=find_label
                )
                self._call_stack.append(
                    _CallFrame(unit_id=unit_id, next_pos=start_pos, current_pos=None)
                )
                self._trampoline_loop()
            except KoiRuntimeError as err:
                err.with_call_stack(self.call_stack())
                raise
            except Exception as err:
                stack = self.call_stack()
                if stack:
                    try:
                        setattr(err, "call_stack", stack)
                    except Exception:
                        pass
                raise
            finally:
                while self._call_stack:
                    frame = self._call_stack.pop()
                    self._cleanup_unit_if_unused(frame.unit_id)
                self._current_command = None
                self._current_ast = None

    def _trampoline_loop(self) -> None:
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
            cmd = ast.command

            try:
                self._dispatch(cmd)
            except _ControlFlowSignal as sig:
                if sig.runtime is not self:
                    raise KoiRuntimeError(
                        "Control flow signal from another runtime",
                        runtime=sig.runtime,
                        call_stack=self.call_stack(),
                    ) from None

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
                elif isinstance(sig, CallSignal):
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
                elif isinstance(sig, ReturnSignal):
                    old_frame = self._call_stack.pop()
                    self._cleanup_unit_if_unused(old_frame.unit_id)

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

    def _notify_lifecycle(self, name: str, env: Any = None) -> None:
        if env is not None:
            envs = [env]
        elif name == "@end":
            envs = list(reversed(self.env_stack))
        else:
            envs = list(self.env_stack)
        for e in envs:
            method_name = self._get_method_name(name)
            if hasattr(e, method_name):
                self._execute_on_env(e, method_name, Command(name))

    def _dispatch(self, cmd: Command) -> Any:
        """Dispatch command through middleware chain."""
        if not self.middleware:
            return self._execute_command(cmd)

        def execute_with_middleware(index: int, current_cmd: Command) -> Any:
            if index >= len(self.middleware):
                return self._execute_command(current_cmd)
            return self.middleware[index](
                self,
                current_cmd,
                lambda c: execute_with_middleware(index + 1, c),
            )

        return execute_with_middleware(0, cmd)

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
        return wrap_handler(self, cmd, handler_method)

    def _execute_command(self, cmd: Command) -> Any:
        self._current_command = cmd
        try:
            method_name = self._get_method_name(cmd.name)
            for env in reversed(self.env_stack):
                if hasattr(env, method_name):
                    return self._execute_on_env(env, method_name, cmd)
            else:
                if cmd.name != "@annotation":
                    raise KoiRuntimeCommandNotFoundError(
                        f"Command '{cmd.name}' not found", runtime=self
                    )
        finally:
            self._current_command = None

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
        pos = (frame.current_pos + 1) if frame.current_pos is not None else frame.next_pos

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
