//! Python bindings for `koiast` span, source location, and spanned AST command types.

use koicore::{AstCommand, LineCol, SourceLocation, Span};
use pyo3::prelude::*;

use crate::command::PyCommand;

/// Half-open UTF-8 byte range `[start, end)` within a source document.
#[pyclass(name = "Span", module = "koilang.core", eq, hash, frozen, from_py_object)]
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct PySpan {
    pub(crate) inner: Span,
}

#[pymethods]
impl PySpan {
    #[new]
    pub fn new(start: usize, end: usize) -> Self {
        Self {
            inner: Span::new(start, end),
        }
    }

    #[getter]
    pub fn start(&self) -> usize {
        self.inner.start
    }

    #[getter]
    pub fn end(&self) -> usize {
        self.inner.end
    }

    pub fn is_empty(&self) -> bool {
        self.inner.is_empty()
    }

    pub fn __len__(&self) -> usize {
        self.inner.len()
    }

    pub fn __repr__(&self) -> String {
        format!("Span({}, {})", self.inner.start, self.inner.end)
    }

    pub fn __str__(&self) -> String {
        self.inner.to_string()
    }
}

impl From<Span> for PySpan {
    fn from(inner: Span) -> Self {
        Self { inner }
    }
}

/// 1-based line number and 1-based UTF-8 character column.
#[pyclass(name = "LineCol", module = "koilang.core", eq, hash, frozen, from_py_object)]
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct PyLineCol {
    pub(crate) inner: LineCol,
}

#[pymethods]
impl PyLineCol {
    #[new]
    pub fn new(line: usize, column: usize) -> Self {
        Self {
            inner: LineCol::new(line, column),
        }
    }

    #[getter]
    pub fn line(&self) -> usize {
        self.inner.line
    }

    #[getter]
    pub fn column(&self) -> usize {
        self.inner.column
    }

    pub fn __repr__(&self) -> String {
        format!("LineCol(line={}, column={})", self.inner.line, self.inner.column)
    }

    pub fn __str__(&self) -> String {
        self.inner.to_string()
    }
}

impl From<LineCol> for PyLineCol {
    fn from(inner: LineCol) -> Self {
        Self { inner }
    }
}

/// Complete human-readable and byte-accurate source location.
#[pyclass(name = "SourceLocation", module = "koilang.core", eq, hash, frozen, from_py_object)]
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct PySourceLocation {
    pub(crate) inner: SourceLocation,
}

#[pymethods]
impl PySourceLocation {
    #[new]
    pub fn new(filename: String, span: PySpan, start: PyLineCol, end: PyLineCol) -> Self {
        Self {
            inner: SourceLocation::new(filename, span.inner, start.inner, end.inner),
        }
    }

    #[getter]
    pub fn filename(&self) -> &str {
        &self.inner.filename
    }

    #[getter]
    pub fn span(&self) -> PySpan {
        self.inner.span.into()
    }

    #[getter]
    pub fn start(&self) -> PyLineCol {
        self.inner.start.into()
    }

    #[getter]
    pub fn end(&self) -> PyLineCol {
        self.inner.end.into()
    }

    #[getter]
    pub fn lineno(&self) -> usize {
        self.inner.start.line
    }

    #[getter]
    pub fn column(&self) -> usize {
        self.inner.start.column
    }

    pub fn __repr__(&self) -> String {
        format!(
            "SourceLocation(filename={:?}, start={}, end={}, span={})",
            self.inner.filename, self.inner.start, self.inner.end, self.inner.span
        )
    }

    pub fn __str__(&self) -> String {
        self.inner.to_string()
    }
}

impl From<SourceLocation> for PySourceLocation {
    fn from(inner: SourceLocation) -> Self {
        Self { inner }
    }
}

/// Spanned AST command retaining exact byte spans, location, and raw logical line text.
#[pyclass(name = "AstCommand", module = "koilang.core", from_py_object)]
#[derive(Debug, Clone, PartialEq)]
pub struct PyAstCommand {
    pub(crate) inner: AstCommand,
}

#[pymethods]
impl PyAstCommand {
    #[getter]
    pub fn name(&self) -> &str {
        self.inner.name()
    }

    #[getter]
    pub fn name_span(&self) -> PySpan {
        self.inner.name_span().into()
    }

    #[getter]
    pub fn span(&self) -> PySpan {
        self.inner.span.into()
    }

    #[getter]
    pub fn location(&self) -> PySourceLocation {
        self.inner.location.clone().into()
    }

    #[getter]
    pub fn raw_text(&self) -> &str {
        &self.inner.raw_text
    }

    #[getter]
    pub fn snippet_base_offset(&self) -> usize {
        self.inner.snippet_base_offset
    }

    /// Convert to a span-free semantic `Command`.
    #[getter]
    pub fn command(&self) -> PyCommand {
        PyCommand::from(self.inner.to_command())
    }

    /// Byte span of the `index`-th positional argument, if present.
    pub fn arg_span(&self, index: usize) -> Option<PySpan> {
        self.inner.arg_span(index).map(PySpan::from)
    }

    /// Full byte span (`key(...)`) of the named parameter `key`, if present.
    pub fn kwarg_span(&self, key: &str) -> Option<PySpan> {
        self.inner.kwarg_span(key).map(PySpan::from)
    }

    /// Inner value byte span of the named parameter `key`, if present.
    pub fn kwarg_value_span(&self, key: &str) -> Option<PySpan> {
        self.inner.kwarg_value_span(key).map(PySpan::from)
    }

    /// Compute the `SourceLocation` of any sub-span inside this command's logical line.
    pub fn location_of(&self, sub_span: PySpan) -> PySourceLocation {
        self.inner.location_of(sub_span.inner).into()
    }

    pub fn __repr__(&self) -> String {
        format!(
            "AstCommand(name={:?}, location={}, span={})",
            self.inner.name(),
            self.inner.location,
            self.inner.span
        )
    }

    pub fn __str__(&self) -> String {
        self.inner.to_command().to_string()
    }
}

impl From<AstCommand> for PyAstCommand {
    fn from(inner: AstCommand) -> Self {
        Self { inner }
    }
}
