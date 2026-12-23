# Multi-File Execution & Jump (`koilang-py`) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Refactor `koilang-py`'s runtime into a trampoline-based multi-file execution engine supporting `#include`/`#call`/`#return`, cross-file jumps with lazy label probing, pluggable `SourceResolver`, and clean `BaseException`-based control-flow signals.

**Architecture:** Split `Runtime` state into per-source `_ScriptUnit` storage (`dict[SourceId, _ScriptUnit]`) and an explicit `list[_CallFrame]` stack driven by a single-level trampoline loop in `Runtime.execute()`. Replace `JumpRequest(KoiRuntimeError)` with `_ControlFlowSignal(BaseException)` (`JumpSignal`, `CallSignal`, `ReturnSignal`) so handler `except Exception:` blocks cannot swallow control flow.

**Tech Stack:** Python 3.10+, `koilang.core` (`Parser`, `Command`), `pytest` (`koilang-py/.venv/bin/python3 -m pytest`).

## Global Constraints

- Design spec: `docs/superpowers/specs/2026-12-22-multi-file-execution-design.md`.
- Zero changes to `koilang-py/rust` or `koicore`.
- No backward-compatibility requirement (pre-stable version).
- Streaming mode (`cache_enabled == False`, default) MUST support `call(target)` and `jump(target)` from start with $O(\text{call\_depth})$ memory and relative path resolution via `_ScriptUnit.resolved_id`.
- Cached mode (`cache_enabled == True`) reuses `Named` units in `Runtime._units` and supports cross-file `position=` and `label=` entries with lazy probing via `find_label` or `Runtime.label_extractor`.
- `call` and `jump` transitions MUST be atomic: resolve, open, and validate entry before mutating `_call_stack`; clean up newly created non-persistent units on failure.
- `_ControlFlowSignal` inherits from `BaseException`, NOT `Exception`.
- `env_stack` is orthogonal to `_call_stack`; `@start`/`@end` fire once per outermost `run_session()`/`execute()`.
- Test command: `cd koilang-py && PYTHONPATH=src .venv/bin/python3 -m pytest`.

---

## File Map

| File | Responsibility |
|------|----------------|
| `src/koilang/runtime/source.py` *(create)* | `SourceId`, `EntryPoint`, `CallFrameInfo`, `SourceResolver` Protocol, `FileSourceResolver`, internal `_ScriptUnit` & `_CallFrame` |
| `src/koilang/runtime/exception.py` *(modify)* | Multi-file `KoiRuntimeError` subclasses with `call_stack`; `_ControlFlowSignal(BaseException)` (`JumpSignal`, `CallSignal`, `ReturnSignal`) |
| `src/koilang/runtime/runtime.py` *(modify)* | Trampoline loop, `_units`, `_call_stack`, `resolver`, `label_extractor`, `max_call_depth`, `call()`, `jump()`, `ret()`, `invalidate_source()`, updated jump/probe/cache methods |
| `src/koilang/runtime/context.py` *(modify)* | Context helpers for `call`, `jump`, `ret`, `current_source`, `current_position`, `call_stack`, `invalidate_source` |
| `src/koilang/runtime/__init__.py` *(modify)* | Export all new types, exceptions, and context functions |
| `tests/test_runtime_source.py` *(create)* | Unit tests for `SourceId`, `EntryPoint`, `FileSourceResolver`, `CallFrameInfo` |
| `tests/test_runtime_cache.py` *(modify)* | Update assertions referencing removed flat private fields (`_command_cache`/`_label_index`) and new exception subclasses |
| `tests/test_advanced_jumps.py` *(modify)* | Update internal label-index check to inspect unit cache via public/unit state |
| `tests/test_multi_file.py` *(create)* | Comprehensive multi-file execution test suite mirroring spec Section 8 |

---

### Task 1: Source & Resolver Primitives (`src/koilang/runtime/source.py`)

**Files:**
- Create: `koilang-py/src/koilang/runtime/source.py`
- Create: `koilang-py/tests/test_runtime_source.py`

**Interfaces:**
- Consumes: `koilang.core.{Command, Parser}`, `koilang.types.StrPathLike`
- Produces:
  - `SourceId` (`named(str)`, `anonymous(int)`, `is_named`, `as_str()`)
  - `EntryPoint` (`start()`, `at_position(int)`, `at_label(str)`)
  - `CallFrameInfo` (`source_id`, `display_name`, `position`, `__str__`)
  - `SourceResolver` (`Protocol`: `resolve_id(target: str, current: Optional[SourceId]) -> SourceId`, `open(source_id: SourceId) -> Union[StrPathLike, IO[str]]`)
  - `FileSourceResolver`
  - `_ScriptUnit`, `_CallFrame`

- [ ] **Step 1: Write failing unit tests in `koilang-py/tests/test_runtime_source.py`**

```python
from pathlib import Path
from koilang.runtime.source import (
    CallFrameInfo,
    EntryPoint,
    FileSourceResolver,
    SourceId,
)


def test_source_id() -> None:
    named = SourceId.named("chapters/ch1.koi")
    assert named.is_named
    assert named.as_str() == "chapters/ch1.koi"
    assert str(named) == "chapters/ch1.koi"

    anon = SourceId.anonymous(3)
    assert not anon.is_named
    assert anon.as_str() is None
    assert str(anon) == "<anon:3>"


def test_file_source_resolver_relative_paths(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    a_file = tmp_path / "a.koi"
    b_file = sub / "b.koi"
    c_file = sub / "c.koi"
    a_file.write_text("#cmd a\n", encoding="utf-8")
    b_file.write_text("#cmd b\n", encoding="utf-8")
    c_file.write_text("#cmd c\n", encoding="utf-8")

    resolver = FileSourceResolver()
    a_id = resolver.resolve_id(str(a_file), None)
    b_id = resolver.resolve_id("sub/b.koi", a_id)
    c_id = resolver.resolve_id("c.koi", b_id)
    back_a = resolver.resolve_id("../a.koi", c_id)

    assert back_a == a_id
    opened = resolver.open(c_id)
    assert Path(str(opened)) == c_file.resolve()


def test_entry_point_and_frame_info() -> None:
    assert EntryPoint.start().kind == "start"
    assert EntryPoint.at_position(5).position == 5
    assert EntryPoint.at_label("intro").label == "intro"

    info = CallFrameInfo(
        source_id=SourceId.named("main.koi"),
        display_name="main.koi",
        position=4,
    )
    assert str(info) == "main.koi@4"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd koilang-py && PYTHONPATH=src .venv/bin/python3 -m pytest tests/test_runtime_source.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'koilang.runtime.source'`.

- [ ] **Step 3: Implement `koilang-py/src/koilang/runtime/source.py`**

```python
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import IO, Dict, List, Literal, Optional, Protocol, Union

from ..core import Command, Parser
from ..types import StrPathLike


@dataclass(frozen=True)
class SourceId:
    """Unique identifier for a loaded script source."""

    kind: Literal["named", "anonymous"]
    value: Union[str, int]

    @classmethod
    def named(cls, key: str) -> SourceId:
        return cls(kind="named", value=key)

    @classmethod
    def anonymous(cls, ident: int) -> SourceId:
        return cls(kind="anonymous", value=ident)

    @property
    def is_named(self) -> bool:
        return self.kind == "named"

    def as_str(self) -> Optional[str]:
        if self.kind == "named":
            return str(self.value)
        return None

    def __str__(self) -> str:
        if self.kind == "named":
            return str(self.value)
        return f"<anon:{self.value}>"


@dataclass(frozen=True)
class EntryPoint:
    """Entry location within a target script unit."""

    kind: Literal["start", "position", "label"]
    position: Optional[int] = None
    label: Optional[str] = None

    @classmethod
    def start(cls) -> EntryPoint:
        return cls(kind="start")

    @classmethod
    def at_position(cls, position: int) -> EntryPoint:
        return cls(kind="position", position=position)

    @classmethod
    def at_label(cls, label: str) -> EntryPoint:
        return cls(kind="label", label=label)


@dataclass(frozen=True)
class CallFrameInfo:
    """Read-only snapshot of an active execution frame for diagnostics."""

    source_id: SourceId
    display_name: str
    position: Optional[int]

    def __str__(self) -> str:
        if self.position is not None:
            return f"{self.display_name}@{self.position}"
        return self.display_name


class SourceResolver(Protocol):
    """Two-step pluggable source resolver."""

    def resolve_id(self, target: str, current: Optional[SourceId]) -> SourceId:
        """Resolve target relative to current into a canonical SourceId."""
        ...

    def open(self, source_id: SourceId) -> Union[StrPathLike, IO[str]]:
        """Open a file path or IO[str] for the given resolved SourceId."""
        ...


class FileSourceResolver:
    """Default local filesystem resolver supporting relative paths."""

    def resolve_id(self, target: str, current: Optional[SourceId]) -> SourceId:
        if os.path.isabs(target):
            combined = target
        elif current is not None and current.is_named:
            cur_path = current.as_str() or ""
            base = os.path.dirname(cur_path)
            combined = os.path.join(base, target) if base else target
        else:
            combined = os.path.abspath(target)

        if os.path.exists(combined):
            normalized = os.path.realpath(combined)
        else:
            normalized = os.path.normpath(os.path.abspath(combined))
        return SourceId.named(normalized)

    def open(self, source_id: SourceId) -> Union[StrPathLike, IO[str]]:
        path = source_id.as_str()
        if path is None:
            raise ValueError(f"FileSourceResolver cannot open anonymous source {source_id}")
        if not os.path.exists(path):
            raise FileNotFoundError(f"Source file not found: {path}")
        return path


@dataclass
class _ScriptUnit:
    id: SourceId
    resolved_id: Optional[SourceId]
    display_name: str
    parser: Optional[Parser]
    commands: List[Command] = field(default_factory=list)
    labels: Dict[str, int] = field(default_factory=dict)
    labels_scanned_up_to: int = 0
    eof_reached: bool = False
    persistent: bool = False


@dataclass
class _CallFrame:
    unit_id: SourceId
    next_pos: int = 0
    current_pos: Optional[int] = None
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd koilang-py && PYTHONPATH=src .venv/bin/python3 -m pytest tests/test_runtime_source.py`
Expected: PASS (3 passed).

- [ ] **Step 5: Commit Task 1**

```bash
git -C koilang-py add src/koilang/runtime/source.py tests/test_runtime_source.py
git -C koilang-py commit -m "feat(runtime): add SourceId, EntryPoint, and FileSourceResolver"
```

---

### Task 2: Exceptions & `BaseException` Control-Flow Signals (`src/koilang/runtime/exception.py`)

**Files:**
- Modify: `koilang-py/src/koilang/runtime/exception.py`
- Modify: `koilang-py/tests/test_runtime_source.py` (add exception & signal hierarchy tests)

**Interfaces:**
- Consumes: `koilang.runtime.source.{CallFrameInfo, EntryPoint}`
- Produces:
  - `KoiRuntimeError`, `KoiRuntimeCommandNotFoundError`, `KoiSourceError`, `KoiMaxCallDepthError`, `KoiLabelNotFoundError`, `KoiCacheRequiredError`, `KoiPositionError`
  - `_ControlFlowSignal(BaseException)`, `JumpSignal`, `CallSignal`, `ReturnSignal`

- [ ] **Step 1: Add failing test for error hierarchy and `BaseException` signal isolation in `tests/test_runtime_source.py`**

```python
from koilang.runtime.exception import (
    CallSignal,
    JumpSignal,
    KoiCacheRequiredError,
    KoiLabelNotFoundError,
    KoiMaxCallDepthError,
    KoiPositionError,
    KoiRuntimeError,
    KoiSourceError,
    ReturnSignal,
    _ControlFlowSignal,
)


def test_control_flow_signals_not_caught_by_exception() -> None:
    assert issubclass(JumpSignal, _ControlFlowSignal)
    assert issubclass(CallSignal, _ControlFlowSignal)
    assert issubclass(ReturnSignal, _ControlFlowSignal)
    assert not issubclass(_ControlFlowSignal, Exception)

    assert issubclass(KoiSourceError, KoiRuntimeError)
    assert issubclass(KoiMaxCallDepthError, KoiRuntimeError)
    assert issubclass(KoiLabelNotFoundError, KoiRuntimeError)
    assert issubclass(KoiCacheRequiredError, KoiRuntimeError)
    assert issubclass(KoiPositionError, KoiRuntimeError)

    info = CallFrameInfo(SourceId.named("a.koi"), "a.koi", 2)
    err = KoiMaxCallDepthError(limit=4, call_stack=[info])
    assert "4" in str(err)
    assert "a.koi@2" in str(err)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd koilang-py && PYTHONPATH=src .venv/bin/python3 -m pytest tests/test_runtime_source.py::test_control_flow_signals_not_caught_by_exception`
Expected: FAIL with `ImportError`.

- [ ] **Step 3: Implement `koilang-py/src/koilang/runtime/exception.py`**

```python
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, List, Optional, Sequence

if TYPE_CHECKING:
    from ..core import Command
    from .runtime import Runtime
    from .source import CallFrameInfo, EntryPoint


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
    """Internal control-flow signal; inherits BaseException so handlers' `except Exception:` won't swallow it."""

    def __init__(self, *, runtime: Runtime) -> None:
        self.runtime = runtime
        super().__init__()


class JumpSignal(_ControlFlowSignal):
    """Internal signal requesting an in-place frame jump or cross-file switch."""

    def __init__(
        self,
        target: Any,
        entry: EntryPoint,
        *,
        runtime: Runtime,
        find_label: Optional[Callable[[Command], Optional[str]]] = None,
    ) -> None:
        self.target = target
        self.entry = entry
        self.find_label = find_label
        super().__init__(runtime=runtime)


class CallSignal(_ControlFlowSignal):
    """Internal signal requesting pushing a new call frame."""

    def __init__(
        self,
        target: Any,
        entry: EntryPoint,
        *,
        runtime: Runtime,
        find_label: Optional[Callable[[Command], Optional[str]]] = None,
    ) -> None:
        self.target = target
        self.entry = entry
        self.find_label = find_label
        super().__init__(runtime=runtime)


class ReturnSignal(_ControlFlowSignal):
    """Internal signal requesting popping the current call frame."""

    def __init__(self, *, runtime: Runtime) -> None:
        super().__init__(runtime=runtime)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd koilang-py && PYTHONPATH=src .venv/bin/python3 -m pytest tests/test_runtime_source.py`
Expected: PASS (4 passed).

- [ ] **Step 5: Commit Task 2**

```bash
git -C koilang-py add src/koilang/runtime/exception.py tests/test_runtime_source.py
git -C koilang-py commit -m "feat(runtime): add multi-file runtime exceptions and BaseException control-flow signals"
```

---

### Task 3: Trampoline `Runtime`, `context.py`, and `__init__.py`

**Files:**
- Modify: `koilang-py/src/koilang/runtime/runtime.py`
- Modify: `koilang-py/src/koilang/runtime/context.py`
- Modify: `koilang-py/src/koilang/runtime/__init__.py`
- Modify: `koilang-py/tests/test_runtime_cache.py`
- Modify: `koilang-py/tests/test_advanced_jumps.py`

**Interfaces:**
- Consumes: `source.py`, `exception.py`
- Produces:
  - `Runtime.__init__(middleware=None, config=None, *, resolver=None, label_extractor=None, max_call_depth=64, cache_enabled=False)`
  - `Runtime.execute(source, *, position=None, label=None, find_label=None)`
  - `Runtime.call(target=None, *, position=None, label=None, find_label=None) -> NoReturn`
  - `Runtime.jump(target=None, *, position=None, label=None, find_label=None) -> NoReturn`
  - `Runtime.ret() -> NoReturn`
  - `Runtime.current_source() -> Optional[SourceId]`
  - `Runtime.current_position() -> Optional[int]`
  - `Runtime.get_current_position() -> int`
  - `Runtime.call_stack() -> List[CallFrameInfo]`
  - `Runtime.invalidate_source(source_id: SourceId) -> None`
  - Matching context helpers in `context.py` and re-exports in `__init__.py`

- [ ] **Step 1: Rewrite `koilang-py/src/koilang/runtime/runtime.py` with trampoline loop and multi-file primitives**

Key behaviors to implement verbatim:
1. Constructor initializes `_units: dict[SourceId, _ScriptUnit] = {}`, `_call_stack: list[_CallFrame] = []`, `_resolver: SourceResolver = resolver or FileSourceResolver()`, `_label_extractor = label_extractor`, `_max_call_depth = max_call_depth`, `_cache_enabled = cache_enabled`, `_next_anon_id = 1`.
2. `_make_entry(position, label) -> EntryPoint`: raises `ValueError` if both `position` and `label` are provided; returns `EntryPoint.at_position(position)` / `EntryPoint.at_label(label)` / `EntryPoint.start()`.
3. `_resolve_target_and_entry(target, entry, find_label=None) -> tuple[SourceId, int]`:
   - `target is None`: uses top frame's `unit_id` (`newly_created = False`); raises `KoiRuntimeError` if `_call_stack` is empty.
   - `isinstance(target, (str, os.PathLike))`: resolves `resolved_id = self._resolver.resolve_id(os.fspath(target), current_logical)` (wrapping resolver errors in `KoiSourceError`).
     - If `self._cache_enabled` and `resolved_id in self._units`: reuse `(resolved_id, False)`.
     - Else open via `self._resolver.open(resolved_id)` (wrapping `OSError`/`FileNotFoundError`/resolver errors in `KoiSourceError`), build `Parser(opened, config=self.parser_config)`.
     - Key by `resolved_id` with `persistent=True` when `self._cache_enabled`, else fresh `SourceId.anonymous(self._alloc_anon_id())` with `resolved_id=resolved_id, persistent=False`.
   - Else (direct `IO[str]`): allocate fresh `SourceId.anonymous(...)`, `display_name = getattr(target, "name", "<string>")`, build `Parser(target, config=self.parser_config)`, `persistent=False`.
   - Resolve `entry` on `unit`:
     - `start`: `0`
     - `position`: requires `_cache_enabled` (`KoiCacheRequiredError`); validates `pos >= 0` (`KoiPositionError`); fills `unit.commands` from `unit.parser` up to `pos`; if `pos >= len(unit.commands)` raises `KoiPositionError`.
     - `label`: requires `_cache_enabled` (`KoiCacheRequiredError`); checks `unit.labels`; if missing and `extractor = find_label or self._label_extractor` is available, scans `unit.labels_scanned_up_to..len(unit.commands)` then pulls from `unit.parser` until found or EOF, registering discovered labels with `setdefault`; if still missing raises `KoiLabelNotFoundError`.
   - On any error when `newly_created`: calls `self._cleanup_unit_if_unused(unit_id)` before re-raising.
4. `execute(source, *, position=None, label=None, find_label=None)`:
   - Rejects if `self._call_stack` is non-empty (`KoiRuntimeError`).
   - Enters `with self.run_session():`, resolves initial `(unit_id, start_pos)`, pushes `_CallFrame(unit_id=unit_id, next_pos=start_pos)`, runs trampoline loop catching `_ControlFlowSignal`:
     - Validates `sig.runtime is self`.
     - `JumpSignal`: resolves target & entry atomically; if `sig.target is None`, updates `top_frame.next_pos = target_pos`; else pops old frame + cleanup and pushes new `_CallFrame`.
     - `CallSignal`: checks `len(self._call_stack) < self._max_call_depth` (else raises `KoiMaxCallDepthError(self._max_call_depth, runtime=self, call_stack=self.call_stack())`); resolves target & entry atomically; pushes new `_CallFrame`.
     - `ReturnSignal`: pops top frame + cleanup.
   - Attaches `call_stack` on `KoiRuntimeError` / `KoiParseError` (via `with_call_stack` or `setattr(exc, "call_stack", stack)` on parse errors) before unwinding; in `finally:` cleans up any remaining frames on `_call_stack` and calls `_cleanup_unit_if_unused`.
5. `scan_and_jump(strategy, offset=0)` and `probe_until(strategy)`:
   - Operate on top frame's unit (`current_pos + 1` onward for `scan_and_jump`, `len(unit.commands)` / scanning forward for `probe_until`).
   - `scan_and_jump` fills cache up to `target = pos + offset` if `offset > 0`; if `target < 0` raises `KoiPositionError`; if `target == len(unit.commands)` and `unit.eof_reached` and `offset > 0`, raises `JumpSignal(None, EntryPoint.at_position_allow_eof)` or handles `target == len(unit.commands)` cleanly via an internal `_allow_eof_pos` flag on `JumpSignal` so jumping past the final `#endif` terminates cleanly while explicit `jump_to_position(10)` still raises `KoiPositionError`!
   - `probe_until` fills cache until `strategy` returns `True` or EOF and returns `None` synchronously (so handlers can run code after `probe_until`).
6. `disable_cache()` and `invalidate_source(source_id)`: exact semantics from spec Section 3.3.

- [ ] **Step 2: Update `koilang-py/src/koilang/runtime/context.py` and `koilang-py/src/koilang/runtime/__init__.py`**

Add context helpers in `context.py`:
- `call(target=None, *, position=None, label=None, find_label=None)`
- `jump(target=None, *, position=None, label=None, find_label=None)`
- `ret()`
- `current_source() -> Optional[SourceId]`
- `current_position() -> Optional[int]`
- `call_stack() -> List[CallFrameInfo]`
- `invalidate_source(source_id: SourceId) -> None`

Export all new functions, source types (`SourceId`, `EntryPoint`, `CallFrameInfo`, `SourceResolver`, `FileSourceResolver`), and exceptions from `__init__.py`.

- [ ] **Step 3: Update `tests/test_runtime_cache.py` and `tests/test_advanced_jumps.py` for new clean exceptions & unit-based state**

- Replace assertions on `runtime._command_cache` / `runtime._label_index` / `runtime._current_position` with `runtime._units` / public `runtime.current_position()` (or verify behavioral caching via `open` / repeated jumps).
- Replace `pytest.raises(RuntimeError, match="Cache must be enabled")` with `pytest.raises(KoiCacheRequiredError)` and `pytest.raises(ValueError, match="Position 10 not available")` with `pytest.raises(KoiPositionError)`.

- [ ] **Step 4: Run full existing test suite**

Run: `cd koilang-py && PYTHONPATH=src .venv/bin/python3 -m pytest tests/test_runtime.py tests/test_runtime_cache.py tests/test_advanced_jumps.py tests/test_runtime_source.py`
Expected: PASS (all tests pass).

- [ ] **Step 5: Commit Task 3**

```bash
git -C koilang-py add src/koilang/runtime/runtime.py src/koilang/runtime/context.py src/koilang/runtime/__init__.py tests/test_runtime_cache.py tests/test_advanced_jumps.py
git -C koilang-py commit -m "feat(runtime): implement trampoline multi-file runtime and unified call/jump/ret"
```

---

### Task 4: Comprehensive Multi-File Test Suite (`tests/test_multi_file.py`)

**Files:**
- Create: `koilang-py/tests/test_multi_file.py`

**Interfaces:**
- Consumes: Public API of `koilang.runtime`

- [ ] **Step 1: Create `koilang-py/tests/test_multi_file.py` covering all spec Section 8 scenarios**

Include tests for:
1. `test_streaming_nested_include_and_relative_paths`: `a.koi -> sub/b.koi -> c.koi -> back to b -> back to a` with `cache_enabled=False`.
2. `test_streaming_early_return`: `#return` skips rest of child file and resumes caller.
3. `test_streaming_switch_does_not_grow_call_stack`: `jump(next_file)` switches > `max_call_depth` (e.g. 20 switches with `max_call_depth=4`) without overflow.
4. `test_cached_include_reuses_unit_without_reopening`: counting mock `SourceResolver` verifies `open()` called once across 3 `#include`s; `invalidate_source()` forces re-open.
5. `test_cross_file_jump_to_label_with_lazy_probing`: `a.koi` executes `jump("b.koi", label="target")` on a never-executed file using `label_extractor`.
6. `test_ping_pong_cross_file_jumps`: `a.koi <-> b.koi` jumping back and forth between labels reusing cached units.
7. `test_same_file_subroutine_call_and_recursion`: `call(None, label="sub")` + `ret()` with bounded recursion (`3 -> 2 -> 1 -> 0`).
8. `test_custom_in_memory_resolver_and_direct_stringio`: in-memory dict `SourceResolver` + `call(io.StringIO(...))` mid-execution.
9. `test_cycle_include_hits_max_call_depth_with_stack`: `a -> b -> a` raises `KoiMaxCallDepthError` carrying `call_stack`.
10. `test_atomic_rollback_on_missing_file_and_label`: missing file / missing label / out-of-bounds position preserves call stack on error without corrupting state.
11. `test_streaming_mode_rejects_position_and_label_entries`: raises `KoiCacheRequiredError`.
12. `test_handler_except_exception_does_not_swallow_signals`: handler wraps `call(...)` / `jump(...)` / `ret()` in `try: ... except Exception: ...` and control flow still works.
13. `test_lifecycle_hooks_and_env_stack_orthogonality`: `at_start` / `at_end` fire once across multi-file `#include` + `jump`; `env_enter` inside included file persists after returning.
14. `test_dynamic_cache_switching_across_files`: `enable_cache()` and `disable_cache()` mid-execution across files work cleanly.

- [ ] **Step 2: Run entire `koilang-py` test suite**

Run: `cd koilang-py && PYTHONPATH=src .venv/bin/python3 -m pytest`
Expected: PASS (all tests pass).

- [ ] **Step 3: Commit Task 4**

```bash
git -C koilang-py add tests/test_multi_file.py
git -C koilang-py commit -m "test(runtime): add comprehensive multi-file execution and jump tests"
```
