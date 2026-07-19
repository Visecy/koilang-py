# Design: Make `PyWriter.close()` Release Its Output Resource

## Status

Approved — ready for implementation planning.

## Context

`koilang-py` exposes a Rust-backed `Writer` class in `koilang.core`. The binding lives in [`rust/src/writer.rs`](../../../../rust/src/writer.rs). Its `close()` method is currently a no-op:

```rust
pub fn close(&mut self) -> PyResult<()> {
    self.writer.as_mut();
    Ok(())
}
```

The underlying `koicore` 0.2.4 `Writer<T>` owns its output target `T`, and `T` in the Python binding is [`WriterTarget`](../../../../rust/src/writer.rs#L24-L27), which can be either a Python file-like object wrapped by [`PyIoWrapper`](../../../../rust/src/io.rs#L17-L22) or a Rust `std::fs::File` opened from a path.

Because `close()` does nothing, resources are only released when the Python `Writer` instance is garbage-collected. This causes practical problems such as:

- Files opened by the binding are not flushed/closed promptly.
- Context-manager usage cannot guarantee the file is closed at the end of the `with` block.
- Python file-like objects passed to `Writer` are never explicitly closed by the binding.

## Goals

1. `Writer.close()` must flush and release the underlying output resource.
2. For path-created writers, the OS file must be closed.
3. For user-supplied Python file-like objects, the Python object’s `.close()` method must be invoked.
4. After `close()`, subsequent write operations must raise `ValueError("I/O operation on closed writer")`.
5. `close()` must be idempotent.
6. No `unwrap`/`expect` on the production path.
7. Keep changes local to the Python bindings; do not modify the external `koicore` crate.

## Non-Goals

- Reopening a closed writer.
- Adding a public `closed` property to the Python API (only the existing `close()` behavior is fixed).
- Changing number/string formatting or indentation behavior.

## Design

### State representation

Change [`PyWriter`](../../../../rust/src/writer.rs#L225-L229) from owning a `Writer<WriterTarget>` directly to owning an optional one plus a closed flag:

```rust
#[pyclass(name = "Writer", module = "koilang.core.writer")]
pub struct PyWriter {
    writer: Option<Writer<WriterTarget>>,
    closed: bool,
}
```

- `writer == None` means the writer has been closed and its resources released.
- `closed` is the authoritative flag for Python-visible state and error messages.

### Helper for safe access

Introduce a private helper that avoids `unwrap`:

```rust
impl PyWriter {
    fn ensure_open(&mut self) -> PyResult<&mut Writer<WriterTarget>> {
        match self.writer.as_mut() {
            Some(writer) => Ok(writer),
            None => Err(PyValueError::new_err("I/O operation on closed writer")),
        }
    }
}
```

Every mutating public method calls `ensure_open()` first.

### Closing the output target

Add a `close()` method to `WriterTarget`:

```rust
impl WriterTarget {
    fn close(&mut self) -> io::Result<()> {
        match self {
            WriterTarget::Py(w) => w.close(),
            WriterTarget::Rust(f) => f.flush(),
        }
    }
}
```

Add `PyIoWrapper::close()` in [`rust/src/io.rs`](../../../../rust/src/io.rs) to call the Python object’s `.close()` method under the GIL.

`PyWriter::close()` performs:

1. If `self.closed`, return `Ok(())`.
2. Get the inner writer via `ensure_open()`.
3. Flush the underlying target through `writer.as_mut().as_mut().flush()`.
4. Call `WriterTarget::close()`.
5. Set `self.writer = None` and `self.closed = true`.

Flushing before dropping is necessary because `koicore` may not flush on every write.

### Error handling

- Flush failures during `close()` are converted to `PyValueError`, but the writer is still marked closed and the resource dropped.
- Failures from Python `.close()` are converted to `PyValueError`.
- Writes after close raise `ValueError` from `ensure_open()`.

### Data flow

```text
User calls writer.close()
        |
        v
   +----------------+
   |  PyWriter      |
   |  close()       |
   +-------+--------+
           | already closed? -> return Ok(())
           v
      flush underlying target
           v
      WriterTarget::close()
           |-- Rust(File)      -> flush, then drop via Option::take
           +-- Py(PyIoWrapper) -> call Python .close()
           v
      self.writer = None
      self.closed = true
```

### Affected files

- [`rust/src/writer.rs`](../../../../rust/src/writer.rs) — `PyWriter` state, `close()`, `ensure_open()`, guard public methods.
- [`rust/src/io.rs`](../../../../rust/src/io.rs) — add `PyIoWrapper::close()`.
- [`tests/test_koicore.py`](../../../../tests/test_koicore.py) — add new test cases.

### API surface

No public Python API changes. The existing stub in [`src/koilang/core.pyi`](../../../../src/koilang/core.pyi#L741-L750) already documents the intended behavior.

## Testing

### Existing coverage

The following tests in [`tests/test_koicore.py`](../../../../tests/test_koicore.py) must continue to pass:

- `test_writer_with_str_path`
- `test_writer_with_pathlib_path`
- `test_writer_context_manager`
- `test_writer_explicit_close`
- `test_write_command_with_options`
- `test_write_command_with_param_options`
- `test_write_command_with_named_param_options`

### New tests

1. `test_writer_close_then_write_raises`
   - Open a writer, call `close()`, then call `write_command()` and verify `ValueError`.
2. `test_writer_double_close_ok`
   - Call `close()` twice; no exception on the second call.
3. `test_writer_closes_python_io`
   - Pass a custom file-like object that records `.close()` calls; verify it is called once during `writer.close()`.
4. `test_writer_context_manager_closes_file`
   - Use `with Writer(path) as writer: ...`; verify the file is readable after the block and that the OS file descriptor is closed.

## Trade-offs considered

| Approach | Pros | Cons |
| --- | --- | --- |
| **A: `Option<Writer<WriterTarget>>` + `closed` flag** | Explicit lifecycle; no upstream changes; no `unwrap`; simplest to test and reason about. | Every method must check the option via helper. |
| B: `WriterTarget::Closed` variant | Keeps `Writer` instance non-optional. | Need a dummy `Write` implementation; less explicit about resource release. |
| C: Modify `koicore` crate | Cleanest if upstream is controllable. | External crate; needs release/fork; out of scope. |

Approach A was selected.

## Risks

- `PyIoWrapper::close()` must acquire the GIL; care is needed to avoid deadlocks or panics if called from contexts where the GIL is not held. `pyo3`’s `Python::with_gil` or the bound API can be used inside the method.
- If a user passes `sys.stdout`, calling `.close()` will close stdout. This matches normal Python file-object semantics and is the intended behavior based on the clarified requirement.

## Future work

None planned. If a `closed` property is ever requested, it can be exposed by returning `self.closed`.
