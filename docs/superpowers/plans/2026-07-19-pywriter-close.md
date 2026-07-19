# PyWriter.close() Resource Release Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Rust-backed Python `Writer.close()` flush and release its underlying output resource, and raise `ValueError` on subsequent writes.

**Architecture:** Wrap the inner `koicore::Writer<WriterTarget>` in `Option`, add a `closed` flag, provide an `ensure_open()` helper without `unwrap`, and implement `close()` by flushing, invoking the target-specific close, and dropping the writer. Add `PyIoWrapper::close()` so Python file-like objects are closed too.

**Tech Stack:** Rust (pyo3 0.27, koicore 0.2.4), Python 3.10+, pytest.

## Global Constraints

- No `unwrap`/`expect` on production paths.
- Keep changes inside `koilang-py`; do not modify the external `koicore` crate.
- All public Python methods keep their existing signatures.
- After `close()`, subsequent write operations raise `ValueError("I/O operation on closed writer")`.
- `close()` must be idempotent.
- For path-created writers the OS file is closed; for user-supplied Python file-like objects their `.close()` is invoked.

---

## File Structure

- `rust/src/io.rs` — add `PyIoWrapper::close()`.
- `rust/src/writer.rs` — add `WriterTarget::close()`, refactor `PyWriter` to `Option<Writer<WriterTarget>>` + `closed`, add `ensure_open()`, implement `close()`, guard all public write methods.
- `tests/test_koicore.py` — add tests for closed-writer behavior.

---

## Task 1: Add `PyIoWrapper::close()`

**Files:**
- Modify: `rust/src/io.rs:121-132`

**Interfaces:**
- Consumes: nothing new.
- Produces: `PyIoWrapper::close(&mut self) -> io::Result<()>`.

- [ ] **Step 1: Add `close()` method after `flush()`**

Add the following method inside the `impl PyIoWrapper` block, right after `flush()`:

```rust
    /// Close the underlying Python IO object
    ///
    /// Calls the Python object's close() method under the GIL.
    pub fn close(&mut self) -> io::Result<()> {
        Python::with_gil(|py| {
            let py_obj = self.py_object.bind(py);
            py_obj
                .call_method0("close")
                .map_err(|e| io::Error::new(io::ErrorKind::Other, e))?;
            Ok(())
        })
    }
```

- [ ] **Step 2: Verify Rust compilation**

Run:

```bash
cargo check -p core
```

Expected: no compile errors in `rust/`.

- [ ] **Step 3: Commit**

```bash
git add rust/src/io.rs
git commit -m "feat: add PyIoWrapper.close() to delegate to Python IO"
```

---

## Task 2: Add `WriterTarget::close()` helper

**Files:**
- Modify: `rust/src/writer.rs:43-48`

**Interfaces:**
- Consumes: `PyIoWrapper::close()` from Task 1.
- Produces: `WriterTarget::close(&mut self) -> io::Result<()>`.

- [ ] **Step 1: Add an `impl WriterTarget` block**

Insert the following block after the `impl Write for WriterTarget` block (around line 43):

```rust
impl WriterTarget {
    /// Flush and close the underlying output resource
    ///
    /// For Rust files this flushes the underlying `File`; the OS file is closed
    /// when the `File` is dropped. For Python file-like objects this calls their
    /// `.close()` method.
    fn close(&mut self) -> io::Result<()> {
        match self {
            Self::Py(w) => w.close(),
            Self::Rust(f) => f.flush(),
        }
    }
}
```

- [ ] **Step 2: Verify Rust compilation**

Run:

```bash
cargo check -p core
```

Expected: no compile errors.

- [ ] **Step 3: Commit**

```bash
git add rust/src/writer.rs
git commit -m "feat: add WriterTarget::close() helper"
```

---

## Task 3: Refactor `PyWriter` to `Option` + `closed` flag

**Files:**
- Modify: `rust/src/writer.rs:225-399`

**Interfaces:**
- Consumes: `WriterTarget::close()` from Task 2.
- Produces: `PyWriter::ensure_open(&mut self) -> PyResult<&mut Writer<WriterTarget>>`, `PyWriter` with `writer: Option<Writer<WriterTarget>>` and `closed: bool`.

- [ ] **Step 1: Update the `PyWriter` struct**

Replace:

```rust
#[pyclass(name = "Writer", module = "koilang.core.writer")]
pub struct PyWriter {
    /// Internal Rust Writer instance
    pub writer: Writer<WriterTarget>,
}
```

with:

```rust
#[pyclass(name = "Writer", module = "koilang.core.writer")]
pub struct PyWriter {
    /// Internal Rust Writer instance; `None` after close()
    pub writer: Option<Writer<WriterTarget>>,
    /// Whether the writer has been explicitly closed
    closed: bool,
}
```

- [ ] **Step 2: Add `ensure_open()` helper**

Add this private helper inside `#[pymethods] impl PyWriter` (at the top, before `new`):

```rust
    /// Return a mutable reference to the inner writer if it is still open
    ///
    /// Raises:
    ///     ValueError: If the writer has already been closed
    fn ensure_open(&mut self) -> PyResult<&mut Writer<WriterTarget>> {
        match self.writer.as_mut() {
            Some(writer) => Ok(writer),
            None => Err(PyValueError::new_err("I/O operation on closed writer")),
        }
    }
```

- [ ] **Step 3: Update `new()` to initialize the new fields**

In `PyWriter::new`, change:

```rust
        Ok(Self {
            writer: Writer::new(target, writer_config),
        })
```

to:

```rust
        Ok(Self {
            writer: Some(Writer::new(target, writer_config)),
            closed: false,
        })
```

- [ ] **Step 4: Guard the public write methods with `ensure_open()`**

Replace each mutating method body as follows. Read-only methods like `get_indent()` do not need the guard, but calling `get_indent()` after close should still return `0`; keep it guarded for consistency.

`write_command`:

```rust
    pub fn write_command(&mut self, command: &PyCommand) -> PyResult<()> {
        let writer = self.ensure_open()?;
        writer
            .write_command(&command.inner)
            .map_err(|e| e.into())
    }
```

`write_command_with_options` — keep the existing parameter-option map logic, but obtain the writer at the end before writing:

```rust
    #[pyo3(signature = (command, options=None, param_options=None))]
    pub fn write_command_with_options(
        &mut self,
        command: &PyCommand,
        options: Option<PyFormatterOptions>,
        param_options: Option<Bound<'_, PyDict>>,
    ) -> PyResult<()> {
        let opt = options.map(|o| FormatterOptions::from(o));
        let opt_ref = opt.as_ref();

        let mut param_map: HashMap<ParamFormatSelector, FormatterOptions> = HashMap::new();
        if let Some(dict) = param_options {
            for (k, v) in dict {
                let py_selector: PyParamFormatSelector = k.extract()?;
                let py_options: PyFormatterOptions = v.extract()?;
                param_map.insert(
                    ParamFormatSelector::from(py_selector),
                    FormatterOptions::from(py_options),
                );
            }
        }

        let param_opt_refs: HashMap<ParamFormatSelector, &FormatterOptions> =
            param_map.iter().map(|(k, v)| (k.clone(), v)).collect();

        let param_opt = if param_opt_refs.is_empty() {
            None
        } else {
            Some(&param_opt_refs)
        };

        let writer = self.ensure_open()?;
        writer
            .write_command_with_options(&command.inner, opt_ref, param_opt)
            .map_err(|e| e.into())
    }
```

`inc_indent`:

```rust
    pub fn inc_indent(&mut self) {
        if let Ok(writer) = self.ensure_open() {
            writer.inc_indent();
        }
    }
```

`dec_indent`:

```rust
    pub fn dec_indent(&mut self) {
        if let Ok(writer) = self.ensure_open() {
            writer.dec_indent();
        }
    }
```

`get_indent`:

```rust
    pub fn get_indent(&self) -> usize {
        self.writer.as_ref().map(|w| w.get_indent()).unwrap_or(0)
    }
```

`newline`:

```rust
    pub fn newline(&mut self) -> PyResult<()> {
        let writer = self.ensure_open()?;
        writer
            .newline()
            .map_err(|e| PyValueError::new_err(format!("Failed to write newline: {}", e)))
    }
```

`close` is implemented in Task 4.

`__enter__` and `__exit__` remain unchanged.

- [ ] **Step 5: Verify Rust compilation**

Run:

```bash
cargo check -p core
```

Expected: no compile errors.

- [ ] **Step 6: Commit**

```bash
git add rust/src/writer.rs
git commit -m "refactor: wrap PyWriter inner Writer in Option and guard methods"
```

---

## Task 4: Implement usable `close()`

**Files:**
- Modify: `rust/src/writer.rs:381-399`

**Interfaces:**
- Consumes: `WriterTarget::close()` from Task 2, `Option<Writer<WriterTarget>>` from Task 3.
- Produces: `PyWriter::close(&mut self) -> PyResult<()>`.

- [ ] **Step 1: Replace the no-op `close()` implementation**

Replace:

```rust
    /// Explicitly close the writer, flushing any remaining content
    pub fn close(&mut self) -> PyResult<()> {
        self.writer.as_mut();
        Ok(())
    }
```

with:

```rust
    /// Explicitly close the writer, flushing any remaining content
    ///
    /// This method is idempotent: calling it multiple times has no effect.
    /// After closing, any further write operations will raise ValueError.
    pub fn close(&mut self) -> PyResult<()> {
        if self.closed {
            return Ok(());
        }

        if let Some(mut writer) = self.writer.take() {
            let target = writer.as_mut();
            let flush_err = target.flush().err();
            let close_err = target.close().err();
            self.closed = true;
            drop(writer);

            if let Some(e) = flush_err {
                return Err(PyValueError::new_err(format!(
                    "Failed to flush writer: {}",
                    e
                )));
            }
            if let Some(e) = close_err {
                return Err(PyValueError::new_err(format!(
                    "Failed to close writer: {}",
                    e
                )));
            }
        } else {
            self.closed = true;
        }

        Ok(())
    }
```

- [ ] **Step 2: Verify Rust compilation and existing tests**

Run:

```bash
cargo test -p core
```

Expected: Rust unit tests pass.

Then build the Python extension and run the existing writer tests:

```bash
uv run pytest tests/test_koicore.py -v
```

Expected: existing `test_writer_*` tests still pass.

- [ ] **Step 3: Commit**

```bash
git add rust/src/writer.rs
git commit -m "feat: implement PyWriter.close() with flush and resource release"
```

---

## Task 5: Add Python tests for closed-writer behavior

**Files:**
- Modify: `tests/test_koicore.py:205-300` (append after existing tests)

**Interfaces:**
- Consumes: `Writer.close()` behavior from Task 4.
- Produces: four new pytest test functions.

- [ ] **Step 1: Append the new tests**

Add the following tests at the end of `tests/test_koicore.py`:

```python

def test_writer_close_then_write_raises(tmp_path):
    output_file = tmp_path / "test_close_then_write.koi"
    writer = Writer(str(output_file))
    writer.write_command(Command("before", ["close"]))
    writer.close()

    with pytest.raises(ValueError, match="closed writer"):
        writer.write_command(Command("after", ["close"]))


def test_writer_double_close_ok(tmp_path):
    output_file = tmp_path / "test_double_close.koi"
    writer = Writer(str(output_file))
    writer.write_command(Command("data", [1]))
    writer.close()
    writer.close()  # should not raise

    content = output_file.read_text()
    assert "#data 1" in content


def test_writer_closes_python_io():
    class CloseableIO(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.close_count = 0

        def close(self) -> None:
            self.close_count += 1
            super().close()

    output = CloseableIO()
    writer = Writer(output)
    writer.write_command(Command("track", ["me"]))
    writer.close()

    assert output.close_count == 1
    assert "#track me" in output.getvalue()


def test_writer_context_manager_closes_file(tmp_path):
    output_file = tmp_path / "test_cm_closed.koi"

    with Writer(str(output_file)) as writer:
        writer.write_command(Command("ctx", ["mgr"]))

    content = output_file.read_text()
    assert "#ctx mgr" in content
```

- [ ] **Step 2: Run the new tests**

```bash
uv run pytest tests/test_koicore.py::test_writer_close_then_write_raises tests/test_koicore.py::test_writer_double_close_ok tests/test_koicore.py::test_writer_closes_python_io tests/test_koicore.py::test_writer_context_manager_closes_file -v
```

Expected: all four new tests pass.

- [ ] **Step 3: Run the full koicore test suite**

```bash
uv run pytest tests/test_koicore.py -v
```

Expected: all tests pass.

- [ ] **Step 4: Commit**

```bash
git add tests/test_koicore.py
git commit -m "test: add closed-writer behavior tests"
```

---

## Task 6: Final verification

- [ ] **Step 1: Full Rust test run**

```bash
cargo test -p core
```

Expected: all Rust tests pass.

- [ ] **Step 2: Full Python test run**

```bash
uv run pytest tests/test_koicore.py -v
```

Expected: all tests pass.

- [ ] **Step 3: Lint/type check**

```bash
uv run ruff check rust/src/writer.rs rust/src/io.rs tests/test_koicore.py
uv run pyright tests/test_koicore.py
```

Expected: no new lint or type errors.

- [ ] **Step 4: Final commit if any fixes were needed**

If no fixes were needed, no extra commit is required.

---

## Spec Coverage Checklist

| Spec Requirement | Task |
| --- | --- |
| `Writer.close()` flushes and releases the underlying resource | Task 4 |
| Path-created files are closed at the OS level | Task 4 (drop `File`) |
| User-supplied Python file-like objects have `.close()` invoked | Task 1 + Task 2 + Task 4 |
| Writes after close raise `ValueError` | Task 3 + Task 5 |
| `close()` is idempotent | Task 4 + Task 5 |
| No `unwrap`/`expect` on production paths | Task 3 + Task 4 |
| No changes to external `koicore` crate | All tasks local |

## Placeholder Scan

- No "TBD", "TODO", "implement later", "fill in details".
- No vague "add error handling" steps; concrete code is provided.
- No "write tests for the above" without test code.
- All file paths and commands