use pyo3::prelude::*;

pub mod ast;
pub mod command;
pub mod error;
pub mod io;
pub mod parser;
pub mod traceback;
pub mod writer;

/// A Python module implemented in Rust.
#[pymodule]
mod core {
    #[pymodule_export]
    use super::ast::{PyAstCommand, PyLineCol, PySourceLocation, PySpan};

    #[pymodule_export]
    use super::command::PyCommand;

    #[pymodule_export]
    use super::parser::PyParser;

    #[pymodule_export]
    use super::error::PyParseError;

    #[pymodule_export]
    use super::writer::{PyParamFormatSelector, PyWriter};
}
