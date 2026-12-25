"""Build the optional local cosine scorer and vector validator in an x64 MSVC developer shell.

Run this file with the instance's Python. No compilation, network access or
package installation takes place on startup. Pass --codec to build only the C++ validator. Use --recall for the optional shared-norm and chronology extension.
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import struct
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path


def build(*, codec=False, recall=False) -> Path:
    """Compile in a temporary directory, smoke test there, then publish atomically."""
    target_dir = Path(__file__).resolve().parents[1] / "astrbot" / "core" / "companion"
    source = target_dir / ("_iris_vector.cpp" if codec else "_vector_math.c")
    if recall:
        source = target_dir / "_iris_recall.cpp"
    cl = shutil.which("cl.exe")
    if (
        os.name != "nt"
        or sys.version_info[:2] != (3, 12)
        or platform.python_implementation() != "CPython"
        or platform.machine().casefold() not in {"amd64", "x86_64"}
        or struct.calcsize("P") != 8
        or not cl
    ):
        raise RuntimeError("Use an x64 MSVC development shell with 64-bit CPython 3.12")
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    if suffix != ".cp312-win_amd64.pyd":
        raise RuntimeError("This interpreter has an unsupported extension ABI")
    destination = source.with_suffix(suffix)
    python_home = Path(sys.base_prefix)
    with tempfile.TemporaryDirectory(prefix=".vector-build-", dir=target_dir) as tmp:
        output = Path(tmp) / destination.name
        subprocess.run(
            [
                cl,
                "/nologo",
                "/O2",
                "/W3",
                "/WX",
                *(["/std:c++17", "/EHsc"] if codec or recall else ["/std:c17"]),
                "/fp:precise",
                "/MD",
                "/LD",
                f"/I{python_home / 'include'}",
                str(source),
                "/link",
                "/NOLOGO",
                "/INCREMENTAL:NO",
                "/Brepro",
                f"/LIBPATH:{python_home / 'libs'}",
                f"/OUT:{output}",
            ],
            cwd=tmp,
            check=True,
        )
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "import sys; sys.path.insert(0,sys.argv[1]); "
                "from _iris_recall import matches,score; "
                "sys.exit(0 if matches('bird',('bird','word'))==(0,) "
                "and score((3.,4.),(3.,4.),5.)==1.0 else 1)"
                if recall
                else "import sys; sys.path.insert(0,sys.argv[1]); "
                "from _iris_vector import freeze, valid; "
                "v=[0.,0.5,-0.25]; "
                "sys.exit(0 if freeze(v)==tuple(v) and valid(v) and not valid([0.]) "
                "and freeze([float('nan')]) is None and freeze([1]) is NotImplemented else 1)"
                if codec
                else "import sys,math,random; sys.path.insert(0,sys.argv[1]); "
                "from _vector_math import cosine; r=random.Random(39); "
                "q=tuple(r.uniform(-1,1) for _ in range(4096)); "
                "v=tuple(r.uniform(-1,1) for _ in q); "
                "norm=lambda x:math.sqrt(sum(z*z for z in x)); "
                "expected=sum(a*b for a,b in zip(q,v))/(norm(q)*norm(v)); "
                "sys.exit(0 if cosine(q,v)==expected and cosine(q,()) is None "
                "and cosine(q,[1]) is NotImplemented else 1)",
                str(tmp),
            ],
            cwd=tmp,
            check=True,
        )
        if not destination.exists() or output.read_bytes() != destination.read_bytes():
            try:
                output.replace(destination)
            except PermissionError:
                if (
                    not destination.exists()
                    or output.read_bytes() != destination.read_bytes()
                ):
                    raise
    return destination


if __name__ == "__main__":
    compiled = build(codec="--codec" in sys.argv, recall="--recall" in sys.argv)
    print(compiled.name, hashlib.sha256(compiled.read_bytes()).hexdigest())
