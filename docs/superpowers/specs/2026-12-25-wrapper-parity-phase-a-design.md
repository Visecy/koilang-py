# Phase A: Rust/Python Wrapper Parity & Bug Fixes Design

**Date:** 2026-12-25
**Scope:** `koilang-py` (paired with `koilang-rs`)

## Goals

Fix the PyO3 `bool` conversion bug and align Python `Runtime` ergonomics and lifecycle semantics with `koilang-rs`.

## Changes

1. **Fix `bool` vs `int` conversion bug** (`rust/src/command.rs`):
   - In `py_to_rs_value`, check `obj.is_instance_of::<PyBool>()` (or `extract::<bool>()` guarded by `PyBool`) before `extract::<i64>()`, because Python `bool` subclasses `int`.
   - Ensures `Command("flag", [True, False])` and `Writer` emit `Value::Bool` rather than `Value::Int(1)` / `Value::Int(0)`.

2. **Add `Runtime.execute_str`** (`src/koilang/runtime/runtime.py`):
   - Signature: `execute_str(self, text: str, *, name: str = "<string>", position: Optional[int] = None, label: Optional[str] = None, find_label: Optional[LabelExtractor] = None) -> None`.
   - Wraps `text` in a lightweight `io.StringIO` subclass carrying `.name = name` and delegates to `self.execute(...)`.

3. **Align `@end` lifecycle order** (`src/koilang/runtime/runtime.py`):
   - In `_notify_lifecycle`, iterate `list(self.env_stack)` for `@start` and `reversed(list(self.env_stack))` for `@end` so environments tear down in LIFO order matching `koilang-rs`, while remaining safe if a hook mutates `env_stack`.

4. **Tests**:
   - `Command` & `Writer` round-trip tests verifying `True` / `False` remain `bool` (not `int`) in basic args, list kwargs, and dict kwargs.
   - `Runtime.execute_str` tests (basic, custom display name in call stack/errors, cached position/label entry).
   - Multi-environment `@start` (bottom-up) and `@end` (top-down LIFO) lifecycle order tests.
