#!/usr/bin/env python
# coding=utf-8

# Copyright 2024 The HuggingFace Inc. team. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Module-name lists: what a script may import without being asked, and what it may never import by default."""

from __future__ import annotations

BASE_BUILTIN_MODULES: tuple[str, ...] = (
    # WriterAgent: leading "from __future__ import" is valid user source
    # (helper_domain inserts bindings after it). "collections" does not
    # authorize "collections.abc"; the submodule is listed exactly.
    "__future__",
    "collections",
    "collections.abc",
    "datetime",
    "itertools",
    "math",
    "queue",
    "random",
    "re",
    "stat",
    "statistics",
    "time",
    "unicodedata",
)

# Native code and fresh interpreters: nothing the guards or an audit hook check holds inside them,
# so a public ``Policy`` never opens these, whatever its import rule says.
UNGUARDABLE_MODULES: tuple[str, ...] = (
    "ctypes",
    "_ctypes",
    "cffi",
    "_cffi_backend",
    "_interpreters",
    "_interpqueues",
    "_interpchannels",
    "_xxsubinterpreters",
    "_xxinterpchannels",
    "interpreters",
    "concurrent.interpreters",
    "concurrent.futures.interpreter",
    "_testcapi",
    "_testinternalcapi",
    "_testlimitedcapi",
)

# Canonical always-blocked dangerous modules (host escape, process spawn, native code, dynamic import, serialization, raw OS, internals)
DANGEROUS_MODULES: tuple[str, ...] = (
    # Process / native code
    "subprocess",
    "_posixsubprocess",
    "pty",
    "multiprocessing",
    "_multiprocessing",
    *UNGUARDABLE_MODULES,
    # Dynamic import / builtins side doors
    "builtins",
    # The worker's start module; a script reads its own __name__ from its state.
    "__main__",
    "importlib",
    "_frozen_importlib",
    "_frozen_importlib_external",
    "_imp",
    "zipimport",
    "runpy",
    # WriterAgent local patch (2026-12): modules whose job is to run code given as text
    "timeit",
    "doctest",
    "code",
    "codeop",
    "bdb",
    "pdb",
    "trace",
    "profile",
    "cProfile",
    "optparse",
    "rlcompleter",
    "_pyrepl",
    "site",
    "test",
    # Import and call what a text names
    "logging.config",
    "pydoc",
    "unittest",
    # Code-running deserialization
    "pickle",
    "marshal",
    "shelve",
    "dill",
    "cloudpickle",
    # Raw OS modules (bypass the os proxy)
    "posix",
    "nt",
)
