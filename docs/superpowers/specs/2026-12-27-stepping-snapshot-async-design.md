# Phase B Design: Stepping, Generators, Snapshot/Restore, and Sync/Async Mixing (`koilang-py`)

## Goals

1. **Explicit stepping & suspension (`start` / `step` / `run_until_yield` / `resume` / `abort`)**:
   - `StepOutcome(kind: Literal["stepped", "yielded", "finished"], value: Any = None)`.
   - Command-level suspension via `runtime.yield_execution(value=None)` (`YieldSignal`) and handler-level generator suspension via Python `yield`.
   - Bidirectional value passing via `resume_with(value)` / `take_resume_value()` (and generator `.send(value)` / `.asend(value)`).
2. **Pythonic generator support (both driver-side and handler-side)**:
   - Driver-side iterators: `iter_steps(...)`, `iter_yields(...)`, `aiter_steps(...)`, `aiter_yields(...)` supporting bidirectional `.send()`/`.asend()` and `try...finally: abort()` cleanup.
   - Handler-side generators: sync `def do_*(...)` with `yield` and async `async def do_*(...)` with `yield`, suspending mid-handler and resuming in-place with the sent value, supporting multiple yields, post-yield control-flow signals (`jump`/`call`/`ret`), and `.close()`/`.aclose()` on `abort()`.
3. **Lightweight execution snapshots (`snapshot` / `restore`)**:
   - `FrameSnapshot(source_id: str, next_pos: int)` & `ExecutionSnapshot(frames: list[FrameSnapshot])` with `to_dict()` / `from_dict()`.
   - `snapshot(include_current: bool = False)` supports resuming at the next command (default) or re-running the current command.
   - Rejects anonymous sources and (unless `include_current=True`) mid-generator suspension with clear errors.
4. **Sync/Async mixing without `asyncio.run()`**:
   - Shared pure-sync state machine core (`_fetch_next_ast`, `_apply_control_flow`, `start`, `abort`, `snapshot`, `restore`).
   - Sync path (`step`, `execute`, `execute_str`, `run_session`) never touches `asyncio`, checks `inspect.iscoroutinefunction` / `inspect.isasyncgenfunction` **before** calling handlers/middlewares, and falls back to `inspect.isawaitable` (closing unawaited coroutines) with a clear `KoiRuntimeError`.
   - Async path (`step_async`, `execute_async`, `execute_str_async`, `run_session_async`, `abort_async`) mixes sync and async handlers (`def` / `async def` / generators / async generators, including `at_start` / `at_end`) and auto-adapts sync and async middlewares.
   - ContextVars (`runtime_ctx`, `command_ctx`) are preserved across `await` and generator `yield`/resumption boundaries.
