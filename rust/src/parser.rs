//! Python bindings for KoiLang parser module.

use pyo3::exceptions::PyValueError;
use pyo3::PyClassGuard;
use pyo3::{prelude::*, types::PyString};
use std::io;

use crate::ast::PyAstCommand;
use crate::command::PyCommand;
use crate::error::raise_parser_err;
use crate::io::PyIoWrapper;
use crate::traceback::add_traceback;
use koicore::parser::{FileInputSource, ParseError, ParseErrorKind, Parser, ParserConfig, TextInputSource};

enum InputSource {
    File(FileInputSource),
    PyIo(PyIoWrapper),
}

impl TextInputSource for InputSource {
    fn next_line(&mut self) -> io::Result<Option<String>> {
        match self {
            InputSource::File(source) => source.next_line(),
            InputSource::PyIo(source) => source.next_line(),
        }
    }

    fn source_name(&self) -> String {
        match self {
            InputSource::File(source) => source.source_name(),
            InputSource::PyIo(source) => source.source_name(),
        }
    }
}

/// Configuration structure for parser behavior.
#[derive(Debug, Default, Clone, FromPyObject)]
pub struct PyParserConfig {
    pub command_threshold: Option<usize>,
    pub skip_annotations: bool,
    pub convert_number_command: bool,
    pub skip_add_traceback: bool,
    pub preserve_empty_lines: bool,
    pub preserve_indent: bool,
}

impl From<PyParserConfig> for ParserConfig {
    fn from(config: PyParserConfig) -> Self {
        Self {
            command_threshold: config.command_threshold.unwrap_or(1),
            skip_annotations: config.skip_annotations,
            convert_number_command: config.convert_number_command,
            preserve_empty_lines: config.preserve_empty_lines,
            preserve_indent: config.preserve_indent,
        }
    }
}

impl TextInputSource for PyIoWrapper {
    fn next_line(&mut self) -> io::Result<Option<String>> {
        Python::attach(|py| {
            let result = self.call_method0(py, "readline");

            match result {
                Ok(line) => {
                    let line = line.bind(py);
                    let line_str: &Bound<'_, PyString> = line.cast().map_err(|_| {
                        io::Error::new(
                            io::ErrorKind::InvalidData,
                            "readline() returned non-string value",
                        )
                    })?;

                    match line_str.is_empty() {
                        Ok(true) => return Ok(None),
                        Err(pyerr) => return Err(io::Error::other(pyerr)),
                        _ => {}
                    }

                    let rust_str = line_str
                        .to_str()
                        .map_err(|e| {
                            io::Error::new(
                                io::ErrorKind::InvalidData,
                                format!("Invalid UTF-8 in input: {}", e),
                            )
                        })?
                        .replace("\r\n", "\n");

                    Ok(Some(rust_str))
                }
                Err(pyerr) => Err(io::Error::other(pyerr)),
            }
        })
    }

    fn source_name(&self) -> String {
        Python::attach(|py| -> String {
            let file = self.bind(py);
            match file.getattr("name") {
                Ok(name_attr) => name_attr
                    .extract::<String>()
                    .unwrap_or_else(|_| "<string>".into()),
                Err(_) => "<string>".into(),
            }
        })
    }
}

fn convert_parse_error(py: Python<'_>, skip_tb: bool, parse_error: Box<ParseError>) -> PyErr {
    if matches!(parse_error.kind, ParseErrorKind::Io(_)) {
        return raise_parser_err(parse_error);
    }
    let filename = parse_error.location.filename.clone();
    let lineno = parse_error.location.start.line;
    let mut exc = raise_parser_err(parse_error);
    if !skip_tb {
        exc = add_traceback(exc, py, &filename, "<koilang>", lineno);
    }
    exc
}

/// Python binding for the KoiLang parser.
#[pyclass(name = "Parser", module = "koilang.core.parser")]
pub struct PyParser {
    config: PyParserConfig,
    inner: Parser<InputSource>,
}

#[pymethods]
impl PyParser {
    #[new]
    #[pyo3(signature = (path_or_file, /, config = None))]
    pub fn new(path_or_file: Bound<'_, PyAny>, config: Option<PyParserConfig>) -> PyResult<Self> {
        let config = config.unwrap_or_default();

        if let Ok(path_str) = path_or_file.extract::<String>() {
            let file_source = FileInputSource::new(path_str)?;
            let parser = Parser::new(InputSource::File(file_source), config.clone().into());
            return Ok(Self {
                config,
                inner: parser,
            });
        }

        if let Ok(path_obj) = path_or_file.getattr("__fspath__") {
            let path_str: String = path_obj.call0()?.extract()?;
            match FileInputSource::new(path_str) {
                Ok(file_source) => {
                    let parser = Parser::new(InputSource::File(file_source), config.clone().into());
                    return Ok(Self {
                        config,
                        inner: parser,
                    });
                }
                Err(e) => {
                    return Err(PyValueError::new_err(format!(
                        "Failed to create file source: {}",
                        e
                    )));
                }
            }
        }

        let py_io_wrapper = PyIoWrapper::new(path_or_file)?;
        let parser = Parser::new(InputSource::PyIo(py_io_wrapper), config.clone().into());
        Ok(Self {
            config,
            inner: parser,
        })
    }

    /// Parse and return the next spanned `AstCommand` (with exact spans and line/col), or `None` at EOF.
    pub fn next_ast(&mut self, py: Python<'_>) -> PyResult<Option<PyAstCommand>> {
        match self.inner.next_ast() {
            Ok(Some(ast)) => Ok(Some(PyAstCommand::from(ast))),
            Ok(None) => Ok(None),
            Err(parse_error) => Err(convert_parse_error(
                py,
                self.config.skip_add_traceback,
                parse_error,
            )),
        }
    }

    /// Parse and return the next span-free `Command`, or `None` at EOF.
    pub fn next_command(&mut self, py: Python<'_>) -> PyResult<Option<PyCommand>> {
        match self.inner.next_command() {
            Ok(Some(command)) => Ok(Some(PyCommand::from(command))),
            Ok(None) => Ok(None),
            Err(parse_error) => Err(convert_parse_error(
                py,
                self.config.skip_add_traceback,
                parse_error,
            )),
        }
    }

    pub fn __iter__(slf: PyClassGuard<'_, Self>) -> PyClassGuard<'_, Self> {
        slf
    }

    pub fn __next__(&mut self, py: Python<'_>) -> PyResult<PyCommand> {
        match self.next_command(py)? {
            Some(command) => Ok(command),
            None => Err(PyErr::new::<pyo3::exceptions::PyStopIteration, ()>(())),
        }
    }

    pub fn process_with(&mut self, py: Python<'_>, callback: Bound<'_, PyAny>) -> PyResult<bool> {
        if !callback.is_callable() {
            return Err(PyValueError::new_err("Callback must be callable"));
        }

        loop {
            match self.inner.next_command() {
                Ok(Some(command)) => {
                    let result = callback.call1((PyCommand::from(command),))?;
                    let should_continue: bool = result.extract()?;
                    if !should_continue {
                        return Ok(false);
                    }
                }
                Ok(None) => return Ok(true),
                Err(parse_error) => {
                    return Err(convert_parse_error(
                        py,
                        self.config.skip_add_traceback,
                        parse_error,
                    ));
                }
            }
        }
    }
}
