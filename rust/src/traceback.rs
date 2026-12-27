//! Helper for attaching a synthetic Python traceback frame pointing to a KoiLang file/line.

use std::ffi::CString;

use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::types::PyDict;

/// Attach a synthetic Python frame `(filename, funcname, lineno)` onto `exc`.
pub fn add_traceback(
    exc: PyErr,
    py: Python<'_>,
    filename: &str,
    funcname: &str,
    lineno: usize,
) -> PyErr {
    let globals = PyDict::new(py);
    let filename = match CString::new(filename) {
        Ok(filename) => filename,
        Err(_) => return PyErr::new::<pyo3::exceptions::PyValueError, _>("Invalid filename"),
    };
    let funcname = match CString::new(funcname) {
        Ok(funcname) => funcname,
        Err(_) => return PyErr::new::<pyo3::exceptions::PyValueError, _>("Invalid funcname"),
    };
    let lineno_c = lineno.min(std::ffi::c_int::MAX as usize) as std::ffi::c_int;
    unsafe {
        let code = ffi::PyCode_NewEmpty(
            filename.as_ptr(),
            funcname.as_ptr(),
            lineno_c,
        );
        if code.is_null() {
            return PyErr::fetch(py);
        }
        let frame = ffi::PyFrame_New(
            ffi::PyThreadState_Get(),
            code,
            globals.as_ptr(),
            std::ptr::null_mut(),
        );
        if frame.is_null() {
            ffi::Py_DecRef(code as *mut ffi::PyObject);
            return PyErr::fetch(py);
        }
        exc.restore(py);
        ffi::PyTraceBack_Here(frame);
        ffi::Py_DecRef(frame as *mut ffi::PyObject);
        ffi::Py_DecRef(code as *mut ffi::PyObject);
    }
    PyErr::fetch(py)
}
