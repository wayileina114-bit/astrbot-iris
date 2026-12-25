/* Optional CPython 3.12 scorer. This code has no database, provider, or
 * authorization access. Inputs are immutable float tuples validated by the
 * host. Keep the same product and summation order as Python sum(x * y ...).
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <math.h>

static inline void accumulate(double value, double *total, double *residual) {
    const double sum = *total + value;
    if (fabs(*total) >= fabs(value)) {
        *residual += (*total - sum) + value;
    } else {
        *residual += (value - sum) + *total;
    }
    *total = sum;
}

static PyObject *cosine(PyObject *self, PyObject *args) {
    (void)self;
    PyObject *query, *candidate;
    if (!PyArg_UnpackTuple(args, "cosine", 2, 2, &query, &candidate)) {
        return NULL;
    }
    if (!PyTuple_CheckExact(query) || !PyTuple_CheckExact(candidate)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    const Py_ssize_t length = PyTuple_GET_SIZE(query);
    if (!length || PyTuple_GET_SIZE(candidate) != length) {
        Py_RETURN_NONE;
    }
    double xx = 0., yy = 0., xy = 0., rx = 0., ry = 0., rd = 0.;
    /* Keep the GIL while inspecting Python objects. Nothing is retained. */
    for (Py_ssize_t i = 0; i < length; ++i) {
        PyObject *left = PyTuple_GET_ITEM(query, i);
        PyObject *right = PyTuple_GET_ITEM(candidate, i);
        if (!PyFloat_CheckExact(left) || !PyFloat_CheckExact(right)) {
            Py_RETURN_NOTIMPLEMENTED;
        }
        const double x = PyFloat_AS_DOUBLE(left);
        const double y = PyFloat_AS_DOUBLE(right);
        accumulate(x * y, &xy, &rd);
        accumulate(x * x, &xx, &rx);
        accumulate(y * y, &yy, &ry);
    }
    const double denom = sqrt(xx + rx) * sqrt(yy + ry);
    if (denom <= 0. || !isfinite(denom) || !isfinite(xy + rd)) {
        Py_RETURN_NONE;
    }
    const double result = (xy + rd) / denom;
    if (!isfinite(result)) {
        Py_RETURN_NONE;
    }
    return PyFloat_FromDouble(result);
}

static PyMethodDef methods[] = {
    {"cosine", cosine, METH_VARARGS, "Score two equally sized immutable float tuples."},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT, "_vector_math", NULL, -1, methods,
    NULL, NULL, NULL, NULL
};

PyMODINIT_FUNC PyInit__vector_math(void) {
    return PyModule_Create(&module);
}
