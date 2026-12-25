// Pure scoring and evidence matching. No storage, policy or process-wide state.
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <array>
#include <cmath>
#include <unordered_map>
#include <new>

namespace {
struct Sum {
    double total = 0., error = 0.;
    void add(double v) noexcept {
        const double t = total + v;
        error += std::fabs(total) >= std::fabs(v)
            ? (total - t) + v : (v - t) + total;
        total = t;
    }
};

// The caller computes the original Python query norm once per retrieval.
PyObject* score(PyObject*, PyObject* const* args, Py_ssize_t n) {
    if (n != 3 || !PyTuple_CheckExact(args[0]) || !PyTuple_CheckExact(args[1])
        || !PyFloat_CheckExact(args[2])) Py_RETURN_NOTIMPLEMENTED;
    const auto length = PyTuple_GET_SIZE(args[0]);
    if (!length || PyTuple_GET_SIZE(args[1]) != length) Py_RETURN_NONE;
    Sum dot, norm;
    for (Py_ssize_t i = 0; i < length; ++i) {
        auto* x = PyTuple_GET_ITEM(args[0], i);
        auto* y = PyTuple_GET_ITEM(args[1], i);
        if (!PyFloat_CheckExact(x) || !PyFloat_CheckExact(y)) Py_RETURN_NOTIMPLEMENTED;
        const double a = PyFloat_AS_DOUBLE(x), b = PyFloat_AS_DOUBLE(y);
        dot.add(a*b);
        norm.add(b*b);
    }
    const double denom = PyFloat_AS_DOUBLE(args[2]) * std::sqrt(norm.total + norm.error);
    if (!(denom > 0.) || !std::isfinite(denom)) Py_RETURN_NONE;
    const double result = (dot.total + dot.error) / denom;
    if (!std::isfinite(result)) Py_RETURN_NONE;
    return PyFloat_FromDouble(result);
}

using Word = std::array<Py_UCS4, 4>;
struct WordHash {
    size_t operator()(const Word& w) const noexcept {
        size_t h = 0;
        for (auto ch : w) h = h * 1000003u + ch;
        return h;
    }
};

// CPython Unicode word characters, including non-BMP and decimal characters.
template<class Emit> void scan(PyObject* s, Py_ssize_t limit, Emit emit) {
    const auto size = PyUnicode_GET_LENGTH(s);
    const int kind = PyUnicode_KIND(s);
    const void* data = PyUnicode_DATA(s);
    Word w{};
    int run = 0;
    for (Py_ssize_t i = 0; i < size && i < limit; ++i) {
        const auto ch = PyUnicode_READ(kind, data, i);
        if (ch != '_' && !Py_UNICODE_ISALNUM(ch)) { run = 0; continue; }
        w = {w[1], w[2], w[3], ch};
        if (++run >= 4) emit(w);
    }
}

// Return only row indices. Caller handles repeated source IDs and the six-hit cap.
PyObject* matches(PyObject*, PyObject* const* args, Py_ssize_t n) {
    if (n != 2 || !PyUnicode_CheckExact(args[0]) || !PyTuple_CheckExact(args[1]))
        Py_RETURN_NOTIMPLEMENTED;
    const auto count = PyTuple_GET_SIZE(args[1]);
    if (count > 256) Py_RETURN_NOTIMPLEMENTED;
    try {
        std::unordered_map<Word, Py_ssize_t, WordHash> index;
        scan(args[0], 1200, [&](const Word& w){ index.emplace(w, -1); });
        if (index.empty()) return PyTuple_New(0);
        for (Py_ssize_t i = 0; i < count; ++i) {
            auto* text = PyTuple_GET_ITEM(args[1],i);
            if (!PyUnicode_CheckExact(text)) Py_RETURN_NOTIMPLEMENTED;
            scan(text, 600, [&](const Word& w) {
                auto hit = index.find(w);
                if (hit != index.end() && hit->second != i)
                    hit->second = hit->second == -1 ? i : -2;
            });
        }
        std::array<bool,256> selected{};
        Py_ssize_t k = 0;
        for (const auto& entry : index) {
            const auto i = entry.second;
            if (i >= 0 && !selected[i]) { selected[i] = true; ++k; }
        }
        auto* out = PyTuple_New(k);
        if (!out) return nullptr;
        Py_ssize_t j = 0;
        for (Py_ssize_t i = 0; i < count; ++i) {
            if (!selected[i]) continue;
            auto* value = PyLong_FromSsize_t(i);
            if (!value) { Py_DECREF(out); return nullptr; }
            PyTuple_SET_ITEM(out, j++, value);
        }
        return out;
    } catch (const std::bad_alloc&) { return PyErr_NoMemory(); }
}
PyMethodDef methods[] = {
    {"score", _PyCFunction_CAST(score), METH_FASTCALL, "Score with a shared query norm."},
    {"matches", _PyCFunction_CAST(matches), METH_FASTCALL, "Return unique four-character matches."},
    {nullptr, nullptr, 0, nullptr}
};
PyModuleDef module = {PyModuleDef_HEAD_INIT, "_iris_recall", nullptr, -1, methods};
}
PyMODINIT_FUNC PyInit__iris_recall(void) { return PyModule_Create(&module); }
