//! Python bindings for KoiLang writer module
//!
//! This module provides Python bindings for the koicore writer functionality,
//! allowing Python code to generate KoiLang text from parsed commands.

use std::collections::HashMap;
use std::fs::File;
use std::io::{self, Write};

use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::{
    prelude::*,
    types::{PyAny, PyDict, PyType},
};

use koicore::writer::{
    FloatFormat, FormatterOptions, NumberFormat, ParamFormatSelector, Writer, WriterConfig,
};

use crate::command::PyCommand;
use crate::io::PyIoWrapper;

/// Enum to handle both Python IO and native Rust files
pub enum WriterTarget {
    Py(PyIoWrapper),
    Rust(File),
}

impl Write for WriterTarget {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        match self {
            Self::Py(w) => w.write(buf),
            Self::Rust(w) => w.write(buf),
        }
    }

    fn flush(&mut self) -> io::Result<()> {
        match self {
            Self::Py(w) => w.flush(),
            Self::Rust(w) => w.flush(),
        }
    }
}

impl WriterTarget {
    /// Flush and close the underlying output resource.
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

/// Selector for parameter format configuration
///
/// This class provides ways to select specific parameters for custom formatting
/// rules. You can select parameters either by their position (0-based index)
/// in the parameter list or by their name for composite parameters.
#[pyclass(name = "ParamFormatSelector", module = "koilang.core.writer", from_py_object)]
#[derive(Debug, PartialEq, Clone)]
pub enum PyParamFormatSelector {
    /// Select parameter by position (0-based index)
    Position(usize),
    /// Select composite parameter by name
    Name(String),
}

#[pymethods]
impl PyParamFormatSelector {
    /// Create a selector by position index
    ///
    /// Args:
    ///     position: 0-based position in the parameter list
    ///
    /// Returns:
    ///     New ParamFormatSelector instance
    #[classmethod]
    pub fn by_position(_cls: &Bound<'_, PyType>, position: usize) -> Self {
        Self::Position(position)
    }

    /// Create a selector by parameter name
    ///
    /// Args:
    ///     name: Name of the composite parameter
    ///
    /// Returns:
    ///     New ParamFormatSelector instance
    #[classmethod]
    pub fn by_name(_cls: &Bound<'_, PyType>, name: &str) -> Self {
        Self::Name(name.to_string())
    }

    /// Check equality with another ParamFormatSelector
    ///
    /// Args:
    ///     other: Another ParamFormatSelector to compare with
    ///
    /// Returns:
    ///     True if both selectors are equivalent
    pub fn __eq__(&self, other: &Self) -> bool {
        self == other
    }

    /// Get hash value for dictionary keys
    ///
    /// Returns:
    ///     Hash value for use in dictionaries and sets
    pub fn __hash__(&self) -> u64 {
        match self {
            Self::Position(pos) => (*pos as u64).wrapping_mul(31),
            Self::Name(name) => name
                .as_bytes()
                .iter()
                .fold(0u64, |acc, &b| acc.wrapping_mul(31).wrapping_add(b as u64)),
        }
    }

    /// Get string representation
    ///
    /// Returns:
    ///     String representation in format: ParamFormatSelector.Position(n) or ParamFormatSelector.Name("name")
    pub fn __str__(&self) -> String {
        match self {
            Self::Position(pos) => format!("ParamFormatSelector.Position({})", pos),
            Self::Name(name) => format!("ParamFormatSelector.Name({:?})", name),
        }
    }
}

impl From<PyParamFormatSelector> for ParamFormatSelector {
    fn from(py_selector: PyParamFormatSelector) -> Self {
        match py_selector {
            PyParamFormatSelector::Position(pos) => ParamFormatSelector::Position(pos),
            PyParamFormatSelector::Name(name) => ParamFormatSelector::Name(name),
        }
    }
}

/// Python bindings for FormatterOptions
/// Formatting options for command output
///
/// This structure defines all the formatting options that can be applied when
/// writing KoiLang commands to output. It controls indentation, whitespace,
/// number formatting, and other presentation aspects.
#[derive(Debug, FromPyObject)]
pub struct PyFormatterOptions {
    /// Number of spaces to use for indentation
    pub indent: usize,
    /// Whether to use tabs for indentation instead of spaces
    pub use_tabs: bool,
    /// Whether to add a newline before the command
    pub newline_before: bool,
    /// Whether to add a newline after the command
    pub newline_after: bool,
    /// Whether to use compact formatting (minimal whitespace)
    pub compact: bool,
    /// Whether to force quotes for names that match variable naming rules
    pub force_quotes_for_vars: bool,
    /// Format to use for numeric values
    pub number_format: String,
    /// Whether to add a newline before this specific parameter
    pub newline_before_param: bool,
    /// Whether to add a newline after this specific parameter
    pub newline_after_param: bool,
    /// Format to use for floating point values
    pub float_format: String,
    /// Whether to override the base options completely
    pub should_override: bool,
}

impl From<PyFormatterOptions> for FormatterOptions {
    fn from(py_options: PyFormatterOptions) -> Self {
        FormatterOptions {
            indent: py_options.indent,
            use_tabs: py_options.use_tabs,
            newline_before: py_options.newline_before,
            newline_after: py_options.newline_after,
            compact: py_options.compact,
            force_quotes_for_vars: py_options.force_quotes_for_vars,
            number_format: if py_options.number_format.is_empty() {
                NumberFormat::Unknown
            } else {
                NumberFormat::Custom(py_options.number_format)
            },
            newline_before_param: py_options.newline_before_param,
            newline_after_param: py_options.newline_after_param,
            float_format: if py_options.float_format.is_empty() {
                FloatFormat::Default
            } else {
                FloatFormat::Custom(py_options.float_format)
            },
            should_override: py_options.should_override,
        }
    }
}

/// Python bindings for WriterConfig
/// Configuration structure for Writer behavior
///
/// This structure holds all configuration options that control how the writer
/// formats KoiLang output. It includes global formatting options that apply to
/// all commands, plus command-specific overrides for special formatting needs.
#[derive(FromPyObject)]
pub struct PyWriterConfig {
    /// Global formatting options
    /// Global formatting options
    pub global_options: PyFormatterOptions,
    /// Command-specific formatting options
    pub command_options: std::collections::HashMap<String, PyFormatterOptions>,
    /// Command threshold (number of # required for commands)
    pub command_threshold: usize,
}

impl From<PyWriterConfig> for WriterConfig {
    fn from(py_config: PyWriterConfig) -> Self {
        Self {
            global_options: FormatterOptions::from(py_config.global_options),
            command_options: py_config
                .command_options
                .into_iter()
                .map(|(k, v)| (k, FormatterOptions::from(v)))
                .collect(),
            command_threshold: py_config.command_threshold,
        }
    }
}

/// Python bindings for Writer
///
/// This class provides functionality to write KoiLang commands to output streams
/// with various formatting options. It handles indentation, number formatting,
/// and can apply custom formatting rules for specific commands or parameters.
#[pyclass(name = "Writer", module = "koilang.core.writer")]
pub struct PyWriter {
    /// Internal Rust Writer instance; `None` after `close()`
    pub writer: Option<Writer<WriterTarget>>,
    /// Whether the writer has been explicitly closed
    closed: bool,
}

impl PyWriter {
    /// Return a mutable reference to the inner writer if it is still open.
    ///
    /// Raises:
    ///     ValueError: If the writer has already been closed
    fn ensure_open(&mut self) -> PyResult<&mut Writer<WriterTarget>> {
        match self.writer.as_mut() {
            Some(writer) => Ok(writer),
            None => Err(PyValueError::new_err("I/O operation on closed writer")),
        }
    }
}

#[pymethods]
impl PyWriter {
    /// Create a new Writer from a Python file-like object or string IO
    ///
    /// Args:
    ///     py_file: Python file-like object with write() and flush() methods
    ///     config: Optional writer configuration
    ///
    /// Returns:
    ///     New Writer instance
    ///
    /// Raises:
    ///     TypeError: If the object doesn't have required write/flush methods
    #[new]
    #[pyo3(signature = (file, /, config=None))]
    pub fn new(
        file: Bound<'_, PyAny>,
        config: Option<PyWriterConfig>,
        _py: Python<'_>,
    ) -> PyResult<Self> {
        let target = if let Ok(path) = file.extract::<String>() {
            // It's a string, treat as path
            WriterTarget::Rust(
                File::create(path)
                    .map_err(|e| PyValueError::new_err(format!("Failed to create file: {}", e)))?,
            )
        } else if file.getattr("__fspath__").is_ok() {
            // It's a PathLike object
            let path = file.extract::<std::path::PathBuf>()?;
            WriterTarget::Rust(
                File::create(path)
                    .map_err(|e| PyValueError::new_err(format!("Failed to create file: {}", e)))?,
            )
        } else {
            // Assume it's a file-like object
            if file.getattr("write").is_err() || file.getattr("flush").is_err() {
                return Err(PyTypeError::new_err(
                    "Object must be a string path, PathLike, or have write() and flush() methods",
                ));
            }
            WriterTarget::Py(PyIoWrapper::new(file)?)
        };

        // Create WriterConfig
        let writer_config = config.map(|c| WriterConfig::from(c)).unwrap_or_default();

        Ok(Self {
            writer: Some(Writer::new(target, writer_config)),
            closed: false,
        })
    }

    /// Write a command using the default formatting options
    ///
    /// Args:
    ///     command: Command object to write
    ///
    /// Returns:
    ///     None
    ///
    /// Raises:
    ///     ValueError: If writing fails
    pub fn write_command(&mut self, command: &PyCommand) -> PyResult<()> {
        let writer = self.ensure_open()?;
        writer.write_command(&command.inner).map_err(|e| e.into())
    }

    /// Write a command with custom formatting options
    ///
    /// Args:
    ///     command: Command object to write
    ///     options: Optional custom formatting options
    ///     param_options: Optional parameter-specific formatting options
    ///
    /// Returns:
    ///     None
    ///
    /// Raises:
    ///     ValueError: If writing fails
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

    /// Increase the indentation level by 1
    ///
    /// This affects subsequent command writes by adding one level of indentation.
    pub fn inc_indent(&mut self) {
        if let Ok(writer) = self.ensure_open() {
            writer.inc_indent();
        }
    }

    /// Decrease the indentation level by 1, but not below 0
    ///
    /// Ensures indentation never goes below zero.
    pub fn dec_indent(&mut self) {
        if let Ok(writer) = self.ensure_open() {
            writer.dec_indent();
        }
    }

    /// Get the current indentation level
    ///
    /// Returns:
    ///     Current indentation level as integer
    pub fn get_indent(&self) -> usize {
        self.writer.as_ref().map(|w| w.get_indent()).unwrap_or(0)
    }

    /// Write a newline character
    ///
    /// Returns:
    ///     None
    ///
    /// Raises:
    ///     ValueError: If writing fails
    pub fn newline(&mut self) -> PyResult<()> {
        let writer = self.ensure_open()?;
        writer
            .newline()
            .map_err(|e| PyValueError::new_err(format!("Failed to write newline: {}", e)))
    }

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

    fn __enter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __exit__(
        &mut self,
        _exc_type: Bound<'_, PyAny>,
        _exc_value: Bound<'_, PyAny>,
        _traceback: Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.close()
    }
}
