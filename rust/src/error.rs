//! Python exception binding for `koicore::parser::ParseError`.

use koicore::parser::{ParseError, ParseErrorKind};
use pyo3::exceptions::PyException;
use pyo3::prelude::*;

use crate::ast::{PySourceLocation, PySpan};

/// Structured parsing error with exact source location and rich diagnostic formatting.
#[pyclass(name = "KoiParseError", subclass, extends = PyException, module = "koilang.core")]
pub struct PyParseError {
    #[pyo3(get)]
    kind: String,
    #[pyo3(get)]
    message: String,
    #[pyo3(get)]
    formatted: String,
    #[pyo3(get)]
    location: PySourceLocation,
    #[pyo3(get)]
    expected: Vec<String>,
    #[pyo3(get)]
    found: Option<String>,
    #[pyo3(get)]
    context: Vec<String>,
}

#[pymethods]
impl PyParseError {
    #[new]
    #[pyo3(signature = (kind, message, formatted, location, expected=Vec::new(), found=None, context=Vec::new()))]
    pub fn new(
        kind: String,
        message: String,
        formatted: String,
        location: PySourceLocation,
        expected: Vec<String>,
        found: Option<String>,
        context: Vec<String>,
    ) -> Self {
        Self {
            kind,
            message,
            formatted,
            location,
            expected,
            found,
            context,
        }
    }

    #[getter]
    pub fn filename(&self) -> &str {
        &self.location.inner.filename
    }

    #[getter]
    pub fn lineno(&self) -> usize {
        self.location.inner.start.line
    }

    #[getter]
    pub fn column(&self) -> usize {
        self.location.inner.start.column
    }

    #[getter]
    pub fn position(&self) -> (usize, usize) {
        (
            self.location.inner.start.line,
            self.location.inner.start.column,
        )
    }

    #[getter]
    pub fn span(&self) -> PySpan {
        self.location.inner.span.into()
    }

    pub fn __str__(&self) -> &str {
        &self.formatted
    }

    pub fn __repr__(&self) -> String {
        format!(
            "KoiParseError(kind={:?}, message={:?}, location={})",
            self.kind, self.message, self.location.inner
        )
    }
}

/// Convert a boxed `koicore::parser::ParseError` into a `PyErr`.
pub fn raise_parser_err(error: Box<ParseError>) -> PyErr {
    if let ParseErrorKind::Io(io_err) = error.kind {
        return io_err.into();
    }

    let kind = error.kind.as_str().to_string();
    let message = error.message();
    let formatted = error.to_string();
    let location = PySourceLocation::from(error.location);
    let expected = error.expected;
    let found = error.found;
    let context = error.context;

    PyErr::new::<
        PyParseError,
        (
            String,
            String,
            String,
            PySourceLocation,
            Vec<String>,
            Option<String>,
            Vec<String>,
        ),
    >((kind, message, formatted, location, expected, found, context))
}
