#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <cmath>

namespace {
// Only inspect exact builtins. Keep the GIL and do not invoke user callbacks.
// Delegate integer conversion and mixed arrays to the portable path.
int validate(PyObject* values) noexcept {
    if (!PyList_CheckExact(values)) return -1;
    bool nonzero = false;
    const Py_ssize_t length = PyList_GET_SIZE(values);
    for (Py_ssize_t i = 0; i < length; ++i) {
        PyObject* item = PyList_GET_ITEM(values, i);
        if (!PyFloat_CheckExact(item)) return -1;
        const double value = PyFloat_AS_DOUBLE(item);
        if (!std::isfinite(value)) return 0;
        nonzero |= value != 0.0;
    }
    return nonzero ? 1 : 0;
}

template<bool materialize>
PyObject* check(PyObject*, PyObject* values) {
    const int state = validate(values);
    if (state < 0) Py_RETURN_NOTIMPLEMENTED;
    if constexpr (materialize) {
        if (!state) Py_RETURN_NONE;
        return PyList_AsTuple(values);
    } else {
        return PyBool_FromLong(state);
    }
}

PyMethodDef methods[] = {
    {"freeze", check<true>, METH_O, "Return a verified immutable float vector."},
    {"valid", check<false>, METH_O, "Check finite, nonzero coordinates without copying."},
    {nullptr, nullptr, 0, nullptr}
};
PyModuleDef module = {PyModuleDef_HEAD_INIT, "_iris_vector", nullptr, -1, methods};
}
PyMODINIT_FUNC PyInit__iris_vector(void) { return PyModule_Create(&module); }
