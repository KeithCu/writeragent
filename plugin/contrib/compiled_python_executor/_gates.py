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
# LibreOffice 24.8 bundles Python 3.9, which evaluates annotations at import time without this future import.
from __future__ import annotations

import ast
import builtins
import difflib
import dis
import importlib.abc
import importlib.machinery
import importlib.util
import inspect
import logging
import operator
import os
import pkgutil
import re
import string as _stdlib_string
import _string
import sys
import threading
import typing
import warnings
import functools
import weakref
from collections import ChainMap
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import Field as _DataclassField
from dataclasses import dataclass
from functools import wraps
from importlib import import_module
from itertools import groupby
from types import BuiltinFunctionType, CellType, CodeType, FrameType, FunctionType, MappingProxyType, MethodType, ModuleType, TracebackType
import types as _types
from typing import Any

if sys.version_info >= (3, 14):
    import annotationlib as _annotationlib
else:
    _annotationlib = None

from ._modules import DANGEROUS_MODULES
from .policy import (
    FILE_OS_FILE_READ_NAMES,
    FILE_OS_NAMES,
    FILE_OS_READ_NAMES,
    FILE_OS_WRITE_NAMES,
    GATED_ROOTS,
    Policy,
    SandboxPolicy,
    active_host,
    active_policy,
    is_own_module,
)

logger = logging.getLogger(__name__)


class CodeError(Exception):
    """A script could not be parsed, broke a sandbox rule, failed while running, or ran out of time."""

    # WriterAgent local patch (2026-11): the user's frames of a runtime failure in
    # CPython traceback layout, with "<sandbox>" as the only file name. Set by executor.py;
    # empty when the code could not be parsed.
    user_traceback: str = ""


class CodeTimeout(CodeError):
    """A script ran past its time limit."""


class InterpreterError(CodeError, ValueError):
    """
    An error raised when the interpreter cannot evaluate a Python expression, due to syntax error or unsupported
    operations.
    """


ERRORS = {
    name: getattr(builtins, name)
    for name in dir(builtins)
    if isinstance(getattr(builtins, name), type) and issubclass(getattr(builtins, name), BaseException)
}

DEFAULT_MAX_LEN_OUTPUT = 50000
MAX_EXECUTION_TIME_SECONDS = 30
ALLOWED_DUNDER_METHODS = frozenset({"__init__", "__str__", "__repr__"})
# String or None. Not an object handle like __class__ or __globals__.
ALLOWED_DUNDER_ATTRIBUTES = frozenset({
    "__doc__",
    "__module__",
    "__name__",
    "__qualname__",
    "__version__",
})

_PRINT_OUTPUTS_KEY = object()

# A script's exception class can define these names itself, and what it gives need not have an end. The slots of
# BaseException hold the real chain. CPython keeps a traceback free of loops, and an exception chain made with
# ``raise a from b`` can only come back to an exception already seen.
_real_traceback = BaseException.__dict__["__traceback__"].__get__
_real_cause = BaseException.__dict__["__cause__"].__get__
_real_context = BaseException.__dict__["__context__"].__get__
_real_suppress_context = BaseException.__dict__["__suppress_context__"].__get__
USER_CODE_FILE = "<sandbox>"
_EARLIER_CELL_FILE = "<earlier cell>"
# WriterAgent local patch (2026-11): CPython's chained-exception connector lines.
_CAUSE_SEPARATOR = "\n\nThe above exception was the direct cause of the following exception:\n\n"
_CONTEXT_SEPARATOR = "\n\nDuring handling of the above exception, another exception occurred:\n\n"


# WriterAgent local patch (2026-12): imported by _validate.py, _rewrite.py and executor.py;
# str.splitlines also breaks on form feed and Unicode separators, which CPython does
# not count as line ends.
PHYSICAL_LINE_END_RE = re.compile(r"\r\n|\r|\n")


def _type_name(exc: BaseException) -> str:
    """The name of the class of *exc*, as a plain ``str`` and without running code of the script.

    A metaclass can override the lookup, and ``type(name, bases, namespace)`` keeps a *name* of the script's own
    subclass of ``str``, whose ``__format__`` would run in an f-string.
    """
    return str.__str__(type.__dict__["__name__"].__get__(type(exc)))


# The script's frames of one exception, innermost first: ((function name, source, filename), node).
_UserFrames = Sequence[tuple[tuple[str, str, str], "ast.stmt | ast.expr | ast.excepthandler"]]


# WriterAgent local patch (2026-11): format one exception's user frames and walk chained exceptions.
def _format_user_frames(exc: BaseException, frames: _UserFrames, code: str) -> str:
    """CPython-style traceback of *exc* with its user *frames*, outermost first.

    Consecutive entries at one line of one function (recursion) print three times,
    then "[Previous line repeated N more times]", as CPython prints them. An
    exception without frames (a ``raise … from`` cause that was never raised)
    prints its last line only, as in CPython.
    """
    lines = ["Traceback (most recent call last):"] if frames else []
    for ((name, source, filename), node), group in groupby(reversed(frames)):
        count = sum(1 for _entry in group)
        display_file = _EARLIER_CELL_FILE if filename == USER_CODE_FILE and source != code else filename
        segment = ast.get_source_segment(source, node)
        entry = f'  File "{display_file}", line {node.lineno}, in {name}'
        if segment:
            entry += f"\n    {PHYSICAL_LINE_END_RE.split(segment, maxsplit=1)[0].strip()}"
        lines.extend([entry] * min(count, 3))
        if count > 3:
            lines.append(f"  [Previous line repeated {count - 3} more times]")
    try:
        # str.__str__ makes a plain str, also when the script's __str__ returns its own subclass (see _type_name).
        message = str.__str__(str(exc))
    except (*_TRACED_ERRORS, SystemExit):
        # A user-defined __str__ can raise, hit the engine's expired deadline (ExecutionTimeoutError is a BaseException,
        # not Exception) or exit, which would end the embedding program. CPython prints this text (traceback.py, _safe_string).
        message = "<exception str() failed>"
    name = _type_name(exc)
    lines.append(f"{name}: {message}" if message else name)
    return "\n".join(lines)


# WriterAgent local patch (2026-11): walk chained exceptions oldest-first without leaking host frames.
def _format_user_traceback(exc: BaseException, code: str, frames_of: Mapping[int, _UserFrames]) -> str:
    """CPython-style traceback of *exc* and the exceptions it chains from, oldest first.

    *frames_of* has the user frames by the ``id`` of the exception. They are not kept on the exception, where the
    script could put its own.

    Exceptions without user frames (raised and caught inside the executor or a
    library) are walked through but not printed, so no host path can appear. An
    empty frame list marks a cause the user named in ``raise … from``; it prints
    as one line. *seen* ends a cycle made with ``raise a from b``.
    """
    blocks: list[str] = []
    seen: set[int] = set()
    link: BaseException | None = exc
    separator = ""
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        frames = frames_of.get(id(link))
        if frames or (blocks and frames is not None):
            blocks.append(_format_user_frames(link, frames, code) + separator)
            separator = _CAUSE_SEPARATOR
        elif not blocks:
            return ""
        cause = _real_cause(link)
        if cause is not None:
            link = cause
        else:
            separator = _CONTEXT_SEPARATOR
            link = None if _real_suppress_context(link) else _real_context(link)
    return "".join(reversed(blocks))


MAX_LENGTH_TRUNCATE_CONTENT = 20000


def truncate_content(content: str, max_length: int = MAX_LENGTH_TRUNCATE_CONTENT) -> str:
    if len(content) <= max_length:
        return content
    else:
        return (
            content[: max_length // 2]
            + f"\n..._This content has been truncated to stay below {max_length} characters_...\n"
            + content[-max_length // 2 :]
        )


def print_outputs_from_state(state: dict[Any, Any] | None) -> str:
    """Return captured stdout from the execution state."""
    if not isinstance(state, dict):
        return ""
    container = state.get(_PRINT_OUTPUTS_KEY)
    if container is not None:
        return str(container)
    return ""


class PrintContainer:
    def __init__(self, max_length: int = DEFAULT_MAX_LEN_OUTPUT):
        self.max_length = max_length
        self._head = ""
        self._tail = ""
        self._truncated = False

    def append(self, text: str) -> None:
        half = self.max_length // 2
        if not self._truncated:
            if len(self._head) + len(text) <= self.max_length:
                self._head += text
                return
            self._truncated = True
            combined = self._head + text
            self._head = combined[:half]
            self._tail = combined[-half:]
        else:
            self._tail = (self._tail + text)[-half:]

    def __iadd__(self, other: Any) -> PrintContainer:
        """Implements the += operator"""
        self.append(str(other))
        return self

    @property
    def value(self) -> str:
        return str(self)

    @value.setter
    def value(self, val: str) -> None:
        self._head = val
        self._tail = ""
        self._truncated = False

    def __str__(self):
        """String representation"""
        if not self._truncated:
            return self._head
        marker = f"\n..._This content has been truncated to stay below {self.max_length} characters_...\n"
        return self._head + marker + self._tail

    def __repr__(self):
        """Representation for debugging"""
        return f"PrintContainer({str(self)!r})"


_PRINT_STACK = threading.local()


def _get_print_stack() -> list[PrintContainer]:
    stack = getattr(_PRINT_STACK, "stack", None)
    if stack is None:
        stack = []
        _PRINT_STACK.stack = stack
    return stack


def _sandboxed_print(*args: Any, **kwargs: Any) -> None:
    unknown = set(kwargs.keys()) - {"sep", "end", "file", "flush"}
    if unknown:
        raise TypeError(f"print() got an unexpected keyword argument '{next(iter(unknown))}'")
    if kwargs.get("file") is not None:
        raise InterpreterError("print() file= is unsupported in the sandbox")
    stack = _get_print_stack()
    if not stack:
        return None
    container = stack[-1]
    sep = kwargs.get("sep", " ")
    if sep is None:
        sep = " "
    end = kwargs.get("end", "\n")
    if end is None:
        end = "\n"
    container.append(sep.join(map(str, args)) + end)
    return None


def is_forbidden_dunder_attribute(name: str) -> bool:
    return (
        name.startswith("__")
        and name.endswith("__")
        and name not in ALLOWED_DUNDER_ATTRIBUTES
        and name not in ALLOWED_DUNDER_METHODS
    )


_GETATTR_SENTINEL = object()


class _SafeFormatter(_stdlib_string.Formatter):
    def get_field(self, field_name: str, args: Any, kwargs: Any) -> Any:
        try:
            first, rest = _string.formatter_field_name_split(field_name)
        except ValueError:
            return super().get_field(field_name, args, kwargs)
        for is_attr, i in rest:
            if is_attr and is_forbidden_dunder_attribute(str(i)):
                raise InterpreterError(f"Forbidden access to dunder attribute: {i}")
        return super().get_field(field_name, args, kwargs)


_NUMPY_CALL_DENIED = ("numpy.ctypeslib", "numpy.f2py", "numpy.distutils", "numpy.testing")

_NUMPY_PICKLE_RULES: dict[str, tuple[int | None, bool]] = {
    "save": (2, True),
    "savez": (None, True),
    "savez_compressed": (None, True),
    "write_array": (3, True),
    "load": (2, False),
    "read_array": (1, False),
}


def _apply_pickle_policy(name: str, args: list[Any] | tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    rule = _NUMPY_PICKLE_RULES.get(name)
    if rule is None:
        return kwargs
    pos_idx, force_false = rule
    allow = kwargs.get("allow_pickle")
    if allow is None and pos_idx is not None and len(args) > pos_idx:
        allow = args[pos_idx]
    if allow is True:
        raise InterpreterError(f"numpy.{name}(allow_pickle=True) is not allowed")
    if allow is None and force_false:
        kwargs = dict(kwargs)
        kwargs["allow_pickle"] = False
    return kwargs


def _limit_pandas_names() -> None:
    """Leave the text of ``eval`` and ``query`` only the columns and the names passed in ``local_dict`` and ``global_dict``.

    WriterAgent local patch (2026-12): pandas fills in the names it is not given from a frame of its
    caller (pandas/core/computation/scope.py, Scope.__init__). Here that is a frame of the engine and
    never the script's. All ways to evaluate text make a Scope, so the limit is set there.
    """
    module = sys.modules.get("pandas.core.computation.scope")
    if module is None or hasattr(module.Scope.__init__, "__wrapped__"):
        return
    initialize = module.Scope.__init__

    @wraps(initialize)
    def limited(self: Any, level: int, global_dict: Any = None, local_dict: Any = None, *args: Any, **kwargs: Any) -> None:
        initialize(self, level, {} if global_dict is None else global_dict, {} if local_dict is None else local_dict, *args, **kwargs)

    module.Scope.__init__ = limited


def _is_other_builtin(value: Any) -> bool:
    """True for a builtin function that a script does not get, or gets in its own version."""
    return isinstance(value, BuiltinFunctionType) and getattr(builtins, value.__name__, None) is value and BASE_PYTHON_TOOLS.get(value.__name__) is not value


def _check_code(code: CodeType, *namespaces: Any) -> dict[str, Any]:
    """Raise when *code* uses what a script may not: a dunder, an import, or a builtin function that is not the script's own.

    A variable may have the name of a builtin (a data column called ``id``). *namespaces* are where the library looks for
    variables, in order. Returns the values found for such names, for the library to use instead of looking again.
    """
    found: dict[str, Any] = {}
    for instruction in dis.get_instructions(code):
        operation, name = instruction.opname, instruction.argval
        if operation.startswith("IMPORT_"):
            raise InterpreterError("Forbidden import in code given as text")
        if not isinstance(name, str) or operation.endswith("_CONST"):
            continue
        if is_forbidden_dunder_attribute(name):
            raise InterpreterError(f"Forbidden access to dunder attribute: {name}")
        if operation not in ("LOAD_NAME", "LOAD_GLOBAL") or not _is_other_builtin(getattr(builtins, name, None)):
            continue
        value = getattr(builtins, name)
        if operation == "LOAD_NAME":  # LOAD_GLOBAL does not see the variables
            for namespace in namespaces:
                try:
                    value = namespace[name]
                    break
                except KeyError:
                    pass
        if _is_other_builtin(value):
            raise InterpreterError(f"Forbidden name in code given as text: {name}")
        found[name] = value
    for constant in code.co_consts:
        if isinstance(constant, CodeType):
            _check_code(constant)
    return found


def _checked_sympy_eval(function: Callable[..., Any]) -> Callable[..., Any]:
    def eval_expr(code: Any, local_dict: Any, global_dict: Any) -> Any:
        if not isinstance(code, CodeType):
            code = compile(str.lstrip(code, " \t"), "<string>", "eval", dont_inherit=True)
        found = _check_code(code, local_dict)
        return function(code, ChainMap(found, local_dict) if found else local_dict, global_dict)

    return eval_expr


def _checked_patsy_eval(function: Callable[..., Any]) -> Callable[..., Any]:
    def eval(self: Any, expr: Any, source_name: str = "<string>", inner_namespace: Any = MappingProxyType({})) -> Any:
        expr = str.strip(expr)
        found = _check_code(compile(expr, source_name, "eval", dont_inherit=True), inner_namespace, *self._namespaces)
        return function(self, expr, source_name, ChainMap(found, inner_namespace) if found else inner_namespace)

    return eval


def _checked_sympy_printer(function: Callable[..., Any]) -> Callable[..., Any]:
    def doprint(self: Any, *args: Any, **kwargs: Any) -> Any:
        source = function(self, *args, **kwargs)
        _check_code(compile(source, "<lambdifygenerated>", "exec", dont_inherit=True))
        return source

    return doprint


# Library code that runs text as Python: (module, class or None, function, how to check it).
# The last one writes the Python that lambdify runs, with text of the caller in it.
_CODE_TEXT_FUNCTIONS: list[tuple[str, str | None, str, Callable[[Callable[..., Any]], Callable[..., Any]]]] = [
    ("sympy.parsing.sympy_parser", None, "eval_expr", _checked_sympy_eval),
    ("patsy.eval", "EvalEnvironment", "eval", _checked_patsy_eval),
    ("sympy.utilities.lambdify", "_EvaluatorPrinter", "doprint", _checked_sympy_printer),
]


_CHECKED_FUNCTIONS: dict[int, Callable[..., Any]] = {}  # id of the library's function: the one with the check


def _with_limited_code_text(val: Any) -> Any:
    """*val*, with the check on it when it is one of ``_CODE_TEXT_FUNCTIONS``.

    WriterAgent local patch (2026-12): text that a library runs as Python may use the names that a script may use.
    Formulas such as ``sympify("x**2 + y")`` keep working. The library itself gets the checked functions as well, on the
    first call here after its import. *val* can be from before that.
    """
    for entry in tuple(_CODE_TEXT_FUNCTIONS):
        module_name, class_name, name, with_check = entry
        module = sys.modules.get(module_name)
        owner = module if class_name is None else getattr(module, class_name, None)
        function = getattr(owner, name, None)
        if function is None:
            continue  # not imported yet
        try:
            _CODE_TEXT_FUNCTIONS.remove(entry)
        except ValueError:
            continue  # another thread has it
        checked = with_check(function)
        checked.__doc__ = function.__doc__
        _CHECKED_FUNCTIONS[id(function)] = checked  # which keeps *function*, and so its id
        setattr(owner, name, checked)
    if type(val) is MethodType:
        checked = _CHECKED_FUNCTIONS.get(id(val.__func__))
        return val if checked is None else MethodType(checked, val.__self__)
    return _CHECKED_FUNCTIONS.get(id(val), val)


# Standard-library functions that run text as Python with the normal builtins, and what the text is:
# "always" for an internal helper, "eval_str" when that argument is true, "hints" for the annotations of
# an argument, "fields" for its dataclass field names. Libraries keep the originals.
_TEXT_RUNNERS = {
    ("annotationlib", "ForwardRef.evaluate"): "always",
    ("dataclasses", "_FuncBuilder"): "always",
    ("dataclasses", "_create_fn"): "always",
    ("dataclasses", "_process_class"): "always",
    ("typing", "ForwardRef._evaluate"): "always",
    ("typing", "_eval_type"): "always",
    ("typing", "evaluate_forward_ref"): "always",
    ("annotationlib", "get_annotations"): "eval_str",
    ("inspect", "Signature.from_callable"): "eval_str",
    ("inspect", "get_annotations"): "eval_str",
    ("inspect", "signature"): "eval_str",
    ("functools", "singledispatch.<locals>.register"): "hints",
    ("functools", "singledispatchmethod.register"): "hints",
    ("typing", "get_type_hints"): "hints",
    ("dataclasses", "dataclass"): "fields",
    ("dataclasses", "dataclass.<locals>.wrap"): "fields",
    ("dataclasses", "make_dataclass"): "fields",
}
# Names, dots, subscripts and unions: enough for a type, and nothing in it is a call or a nested text.
_TYPE_TEXT_RE = re.compile(r"[\w\s.,|\[\]]*")
# Exact types accepted by ``typing.get_type_hints`` and ``singledispatch.register`` without asking the object's ``__class__``.
_HINTS_INSTANCE_TYPES = (FunctionType, ModuleType)
# Exact types of ``list[int]`` and ``typing.Generic[T]``. Only exact aliases without an
# instance ``__mro_entries__`` are resolved for ``make_dataclass``; subclasses and tampered
# aliases are refused.
_GENERIC_ALIAS_TYPES = (_types.GenericAlias, type(typing.List[int]))
_C_CALLABLE_TYPES = (
    BuiltinFunctionType,
    _types.MethodDescriptorType,
    _types.WrapperDescriptorType,
    _types.MethodWrapperType,
    _types.ClassMethodDescriptorType,
)
# Metaclass attributes that could feed the gate one answer and the library another; a plain
# ``__annotations__`` dict on the metaclass itself and C ``__getattribute__`` wrapper descriptors
# (e.g. pybind11 types) are harmless and skipped.
_META_PROTECTED = ("__mro__", "__annotations__", "__annotate__", "__dict__", "__getattribute__", "__dataclass_fields__")
# Attribute hooks on a non-class target's MRO (outside ``object``) that could answer the gate and library differently.
_INSTANCE_ATTR_HOOKS = ("__getattr__", "__getattribute__", "__class__")
_TYPE_MRO_GET = type.__dict__["__mro__"].__get__
_TYPE_DICT_GET = type.__dict__["__dict__"].__get__
_TYPE_ANNOTATIONS_DESC = type.__dict__["__annotations__"]
_TYPE_ANNOTATE_DESC = type.__dict__.get("__annotate__")
_MODULE_ANNOTATIONS_DESC = ModuleType.__dict__["__annotations__"]
_MODULE_ANNOTATE_DESC = ModuleType.__dict__.get("__annotate__")
_UNION_ORIGINS: tuple[Any, ...] = (
    (typing.Union, _types.UnionType) if sys.version_info >= (3, 10) else (typing.Union,)
)


def _text_runner_kind(func: Any) -> str | None:
    return _TEXT_RUNNERS.get((getattr(func, "__module__", None), getattr(func, "__qualname__", None)))


def _is_real_class(value: Any) -> bool:
    return issubclass(type(value), type)


def _is_dispatch_type(value: Any) -> bool:
    if _is_real_class(value):
        return True
    if typing.get_origin(value) in _UNION_ORIGINS:
        return all(_is_real_class(arg) for arg in typing.get_args(value))
    return False


def _is_field_subclass(value: Any) -> bool:
    kind = type(value)
    return kind is not _DataclassField and issubclass(kind, _DataclassField)


def _annotation_texts(annotation: Any, *, _in_literal: bool = False) -> Iterator[str]:
    if isinstance(annotation, typing.ForwardRef):
        if type(annotation) is not typing.ForwardRef:
            raise InterpreterError(f"Forbidden ForwardRef subclass: {type(annotation).__name__}")
        yield annotation.__forward_arg__
    elif isinstance(annotation, str):
        if not _in_literal:
            yield annotation
    elif typing.get_origin(annotation) is typing.Literal:
        # Direct string values inside Literal['a-b'] are literal values, not code; ForwardRef and nested aliases still evaluate.
        for part in getattr(annotation, "__args__", ()):
            yield from _annotation_texts(part, _in_literal=True)
    else:
        for part in getattr(annotation, "__args__", ()):
            yield from _annotation_texts(part)


def _check_metaclass_safe(cls: type) -> None:
    """Refuse a class whose metaclass overrides the attributes the gate and stdlib read."""
    for base in _TYPE_MRO_GET(type(cls)):
        if base in (type, object):
            continue
        ns = _TYPE_DICT_GET(base)
        for attr in _META_PROTECTED:
            if attr not in ns:
                continue
            val = ns[attr]
            if attr == "__annotations__" and type(val) is dict:
                continue
            if attr == "__getattribute__" and type(val) is _types.WrapperDescriptorType:
                continue
            raise InterpreterError(f"Forbidden metaclass override of {attr}")


def _set_trusted_annotate(owner: Any, saved: Any) -> None:
    if _is_real_class(owner) and _TYPE_ANNOTATE_DESC is not None:
        _TYPE_ANNOTATE_DESC.__set__(owner, saved)
    elif type(owner) is ModuleType and _MODULE_ANNOTATE_DESC is not None:
        _MODULE_ANNOTATE_DESC.__set__(owner, saved)
    else:
        owner.__annotate__ = saved


def _read_trusted_annotations(owner: Any, restores: list[tuple[Any, Any]]) -> dict[Any, Any]:
    """Read ``owner``'s annotations through CPython's own descriptors, pinning a 3.14 ``FORWARDREF`` snapshot on ``NameError``."""
    is_cls = _is_real_class(owner)
    if is_cls:
        _check_metaclass_safe(owner)
        stored = _TYPE_DICT_GET(owner).get("__annotations__", _GETATTR_SENTINEL)
        if stored is not _GETATTR_SENTINEL and type(stored) not in (dict, _types.GetSetDescriptorType):
            raise InterpreterError(f"Forbidden __annotations__ type: {type(stored).__name__}")
    try:
        if is_cls:
            raw = _TYPE_ANNOTATIONS_DESC.__get__(owner)
        elif type(owner) is ModuleType:
            raw = _MODULE_ANNOTATIONS_DESC.__get__(owner)
        elif type(owner) is FunctionType:
            raw = owner.__annotations__
        else:
            raw = inspect.getattr_static(owner, "__annotations__", None)
    except AttributeError:
        return {}
    except NameError:
        if _annotationlib is None:
            raise
        if is_cls and _TYPE_ANNOTATE_DESC is not None:
            saved = _TYPE_ANNOTATE_DESC.__get__(owner)
        elif type(owner) is ModuleType and _MODULE_ANNOTATE_DESC is not None:
            saved = _MODULE_ANNOTATE_DESC.__get__(owner)
        else:
            saved = getattr(owner, "__annotate__", None)
        raw = _annotationlib.get_annotations(owner, format=_annotationlib.Format.FORWARDREF)
        if type(raw) is not dict:
            raise InterpreterError(f"Forbidden __annotations__ type: {type(raw).__name__}")
        # Pin the checked snapshot for the call so a custom __annotate__ cannot answer differently when the library reads it.
        if is_cls:
            _TYPE_ANNOTATIONS_DESC.__set__(owner, raw)
        elif type(owner) is ModuleType:
            _MODULE_ANNOTATIONS_DESC.__set__(owner, raw)
        else:
            owner.__annotations__ = raw
        restores.append((owner, saved))
    if raw is None:
        return {}
    if type(raw) is not dict:
        raise InterpreterError(f"Forbidden __annotations__ type: {type(raw).__name__}")
    return raw


def _check_dataclass_owner(owner: type, annotations: dict[Any, Any]) -> None:
    """Refuse non-identifier field names, non-plain ``__dataclass_fields__``, and ``dataclasses.Field`` subclasses."""
    ns = _TYPE_DICT_GET(owner)
    for attr_val in ns.values():
        if _is_field_subclass(attr_val):
            raise InterpreterError(f"Forbidden dataclass Field subclass: {type(attr_val).__name__}")
    raw_fields = ns.get("__dataclass_fields__")
    if raw_fields is None:
        dc_fields: dict[Any, Any] = {}
    elif type(raw_fields) is not dict:
        raise InterpreterError(f"Forbidden __dataclass_fields__ type: {type(raw_fields).__name__}")
    else:
        dc_fields = raw_fields
    field_names: list[Any] = []
    for field in dc_fields.values():
        if type(field) is not _DataclassField:
            raise InterpreterError(f"Forbidden dataclass Field type: {type(field).__name__}")
        field_names.append(field.name)
    names = [*annotations, *field_names]
    # A subclass of str can format as something else than it says it is.
    bad = [name for name in names if type(name) is not str or not name.isidentifier()]
    if bad:
        label = str.__str__(bad[0]) if isinstance(bad[0], str) else type(bad[0]).__name__
        raise InterpreterError(f"Forbidden text in an annotation: {label!r}")


def _caller_module_name() -> str:
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        mod = frame.f_globals.get("__name__")
        if isinstance(mod, str) and not is_own_module(mod):
            return mod
        frame = frame.f_back
    return "__main__"


def _is_trusted_generic_alias(value: Any) -> bool:
    kind = type(value)
    if kind is _types.GenericAlias:
        return True
    return kind in _GENERIC_ALIAS_TYPES and "__mro_entries__" not in object.__getattribute__(value, "__dict__")


def _prepare_make_dataclass_args(
    args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[tuple[Any, ...], dict[str, Any], list[Any]]:
    """Copy and check ``make_dataclass`` arguments once so the library receives the exact validated objects."""
    targets: list[Any] = []
    if len(args) > 1 or "fields" in kwargs:
        field_arg = args[1] if len(args) > 1 else kwargs["fields"]
        if isinstance(field_arg, (str, bytes)):
            raise InterpreterError("Forbidden make_dataclass fields: expected an iterable of field definitions")
        try:
            field_iter = iter(field_arg)
        except TypeError:
            raise InterpreterError("Forbidden make_dataclass fields: expected an iterable of field definitions") from None
        copied: list[Any] = []
        for item in field_iter:
            if isinstance(item, str):
                plain: Any = item
            else:
                try:
                    plain = tuple(item)
                except TypeError:
                    plain = item
            name = plain if isinstance(plain, str) else (plain[0] if isinstance(plain, tuple) and plain else plain)
            if type(name) is not str or not name.isidentifier():
                label = str.__str__(name) if isinstance(name, str) else type(name).__name__
                raise InterpreterError(f"Forbidden text in an annotation: {label!r}")
            if isinstance(plain, tuple) and len(plain) == 3 and _is_field_subclass(plain[2]):
                raise InterpreterError(f"Forbidden dataclass Field subclass: {type(plain[2]).__name__}")
            copied.append(plain)
        if len(args) > 1:
            args = (args[0], copied, *args[2:])
        else:
            kwargs = {**kwargs, "fields": copied}
    orig_bases: tuple[Any, ...] | None = None
    if "bases" in kwargs:
        bases = tuple(kwargs["bases"])
        has_alias = False
        for base in bases:
            if _is_real_class(base):
                continue
            if _is_trusted_generic_alias(base):
                has_alias = True
                continue
            raise InterpreterError(f"Forbidden target for make_dataclass: {type(base).__name__}")
        if has_alias:
            resolved = _types.resolve_bases(bases)
            if resolved is not bases:
                orig_bases = bases
            bases = resolved
        kwargs = {**kwargs, "bases": bases}
        targets.extend(bases)
    ns_arg = kwargs.get("namespace")
    if ns_arg is not None:
        if type(ns_arg) is not dict or "__dataclass_fields__" in ns_arg or "__annotate__" in ns_arg:
            raise InterpreterError("Forbidden namespace for make_dataclass")
        if "__annotations__" in ns_arg:
            ns_ann = ns_arg["__annotations__"]
            if type(ns_ann) is not dict or any(type(name) is not str or not name.isidentifier() for name in ns_ann):
                raise InterpreterError("Forbidden namespace for make_dataclass")
        for attr_val in ns_arg.values():
            if _is_field_subclass(attr_val):
                raise InterpreterError(f"Forbidden dataclass Field subclass: {type(attr_val).__name__}")
    if orig_bases is not None:
        # Pass the resolved classes so make_dataclass does not run resolve_bases again, while preserving __orig_bases__.
        kwargs = {**kwargs, "namespace": {**(ns_arg or {}), "__orig_bases__": orig_bases}}
    # make_dataclass reads its caller's frame for __module__; our wrapper frame would report "dataclasses".
    if sys.version_info >= (3, 12) and kwargs.get("module") is None:
        kwargs = {**kwargs, "module": _caller_module_name()}
    return args, kwargs, targets


def _hints_targets(func: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> list[Any]:
    """Return the objects whose annotations ``func`` will evaluate, or refuse untrusted targets."""
    param = "obj" if func.__qualname__ == "get_type_hints" else "cls"
    try:
        bound = inspect.signature(func).bind_partial(*args, **kwargs).arguments
    except TypeError:
        return []
    if param not in bound:
        return []
    target = bound[param]
    # singledispatch.register evaluates annotations only when cls is not a class or union of classes.
    if param == "cls" and _is_dispatch_type(target):
        return []
    while type(target) is MethodType:
        target = target.__func__
    if _is_real_class(target) or type(target) in _HINTS_INSTANCE_TYPES:
        return [target]
    if type(target) in _C_CALLABLE_TYPES:
        return []
    for base in _TYPE_MRO_GET(type(target)):
        if base is object:
            continue
        ns = _TYPE_DICT_GET(base)
        for attr in _INSTANCE_ATTR_HOOKS:
            if attr in ns:
                raise InterpreterError(f"Forbidden target for {func.__qualname__}: {type(target).__name__}")
    static_ann = inspect.getattr_static(target, "__annotations__", _GETATTR_SENTINEL)
    if static_ann is not _GETATTR_SENTINEL:
        if type(static_ann) is dict:
            return [target]
        raise InterpreterError(f"Forbidden __annotations__ type: {type(static_ann).__name__}")
    static_annotate = inspect.getattr_static(target, "__annotate__", _GETATTR_SENTINEL)
    if static_annotate is not _GETATTR_SENTINEL and static_annotate is not None:
        raise InterpreterError(f"Forbidden target for {func.__qualname__}: {type(target).__name__}")
    return []


def _call_text_runner(func: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Validate and run a ``_TEXT_RUNNERS`` callable, keeping checked snapshots consistent through the call."""
    kind = _text_runner_kind(func)
    if kind is None:
        return func(*args, **kwargs)
    if kind == "always" or (kind == "eval_str" and kwargs.get("eval_str")):
        raise InterpreterError(f"Forbidden call to {func.__module__}.{func.__qualname__}: it runs text as code")
    if kind == "eval_str":
        return func(*args, **kwargs)

    restores: list[tuple[Any, Any]] = []
    orig_cls: Any = None
    result: Any = None
    try:
        if kind == "hints":
            targets = _hints_targets(func, args, kwargs)
        elif func.__qualname__ == "make_dataclass":
            args, kwargs, targets = _prepare_make_dataclass_args(args, kwargs)
        else:
            targets = []
            cls = args[0] if args else kwargs.get("cls")
            if cls is not None:
                if not _is_real_class(cls):
                    raise InterpreterError(f"Forbidden target for {func.__qualname__}: {type(cls).__name__}")
                orig_cls = cls
                targets.append(cls)

        for value in targets:
            if kind == "fields" and not _is_real_class(value):
                raise InterpreterError(f"Forbidden target for {func.__qualname__}: {type(value).__name__}")
            if _is_real_class(value):
                _check_metaclass_safe(value)
                owners: Sequence[Any] = _TYPE_MRO_GET(value)
            else:
                owners = (value,)
            for owner in owners:
                annotations = _read_trusted_annotations(owner, restores)
                if kind == "fields":
                    _check_dataclass_owner(owner, annotations)
                else:
                    texts = [text for annotation in annotations.values() for text in _annotation_texts(annotation)]
                    bad = [
                        text
                        for text in texts
                        if type(text) is not str or "__" in text or not _TYPE_TEXT_RE.fullmatch(text)
                    ]
                    if bad:
                        label = str.__str__(bad[0]) if isinstance(bad[0], str) else type(bad[0]).__name__
                        raise InterpreterError(f"Forbidden text in an annotation: {label!r}")
        result = func(*args, **kwargs)
        return result
    finally:
        for owner, saved in restores:
            _set_trusted_annotate(owner, saved)
            # dataclass(slots=True) returns a new class copied while annotations were pinned; restore __annotate__ there too.
            if owner is orig_cls and result is not None and result is not orig_cls and _is_real_class(result):
                _set_trusted_annotate(result, saved)


def _is_pandas_expression_internal(func: Any) -> bool:
    """True for what is behind ``pandas.eval``: it can read frames of its caller."""
    module = getattr(func, "__module__", "") or ""
    # pandas 2 names this private module as the home of the public ``eval`` itself.
    return module.startswith("pandas.core.computation.") and getattr(func, "__name__", "") != "eval"


_WRAPPED_CALLABLES_WEAK: weakref.WeakKeyDictionary[Any, Any] = weakref.WeakKeyDictionary()
_WRAPPED_CALLABLES_BY_ID: dict[int, Any] = {}
_FINISHED_WRAPPERS: weakref.WeakSet[Any] = weakref.WeakSet()


def _is_ephemeral_callable(func: Any) -> bool:
    """True for closures and bound methods, which are allocated per call and may hold a script's state."""
    if type(func) is MethodType:
        return True
    if type(func) is FunctionType:
        return func.__closure__ is not None
    return type(func) is BuiltinFunctionType and not isinstance(func.__self__, ModuleType)


def _get_cached_wrapped_callable(func: Any) -> Any:
    try:
        return _WRAPPED_CALLABLES_WEAK.get(func)
    except TypeError:
        return _WRAPPED_CALLABLES_BY_ID.get(id(func))


def _set_cached_wrapped_callable(func: Any, wrapped: Any) -> None:
    try:
        _WRAPPED_CALLABLES_WEAK[func] = wrapped
    except TypeError:
        _WRAPPED_CALLABLES_BY_ID[id(func)] = wrapped


def _maybe_wrap_callable(val: Any) -> Any:
    if not callable(val):
        return val
    if type(val) is FunctionType and val in _FINISHED_WRAPPERS:
        return val
    module = getattr(val, "__module__", "") or ""
    name = getattr(val, "__name__", "") or ""
    needs_wrap = False
    if module.startswith("pandas"):
        _limit_pandas_names()
    val = _with_limited_code_text(val)
    if module.startswith("numpy"):
        if name == "load_library" or any(module.startswith(p) for p in _NUMPY_CALL_DENIED):
            needs_wrap = True
        elif name in _NUMPY_PICKLE_RULES:
            needs_wrap = True
    elif module.startswith("pandas") and name in ("read_pickle", "to_pickle"):
        needs_wrap = True
    elif _is_pandas_expression_internal(val):
        needs_wrap = True
    elif _file_io_kind(val) or _text_runner_kind(val):
        needs_wrap = True

    if not needs_wrap:
        return val

    ephemeral = _is_ephemeral_callable(val)
    if not ephemeral:
        cached = _get_cached_wrapped_callable(val)
        if cached is not None:
            return cached

    @wraps(val)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        _reject_sandboxed_file_io(val, args, kwargs)
        if name == "load_library" or any(module.startswith(p) for p in _NUMPY_CALL_DENIED):
            raise InterpreterError(f"Forbidden call to {module}.{name}")
        if module.startswith("pandas") and name in ("read_pickle", "to_pickle"):
            raise InterpreterError(f"Forbidden call to {module}.{name}")
        _reject_pandas_expression_internals(val)
        if name in _NUMPY_PICKLE_RULES:
            kwargs = _apply_pickle_policy(name, args, kwargs)
        return _call_text_runner(val, args, kwargs)

    # ``inspect.unwrap`` reads this and would give C code or a script the unchecked function.
    del _wrapped.__wrapped__
    _FINISHED_WRAPPERS.add(_wrapped)
    if not ephemeral:
        _set_cached_wrapped_callable(val, _wrapped)
    return _wrapped


def safe_getattr(obj: Any, name: str, default: Any = _GETATTR_SENTINEL) -> Any:
    if is_forbidden_dunder_attribute(name):
        raise InterpreterError(f"Forbidden access to dunder attribute: {name}")

    if name in ("format", "format_map"):
        if isinstance(obj, str):
            if name == "format":
                def _str_format(*args: Any, **kwargs: Any) -> str:
                    return _SafeFormatter().vformat(obj, args, kwargs)
                return _str_format
            else:
                def _str_format_map(mapping: Any) -> str:
                    return _SafeFormatter().vformat(obj, (), mapping)
                return _str_format_map
        elif isinstance(obj, type) and issubclass(obj, str):
            if name == "format":
                def _type_str_format(self: Any, *args: Any, **kwargs: Any) -> str:
                    if not isinstance(self, str):
                        raise TypeError(f"descriptor 'format' requires a 'str' object but received a '{type(self).__name__}'")
                    return _SafeFormatter().vformat(self, args, kwargs)
                return _type_str_format
            else:
                def _type_str_format_map(self: Any, mapping: Any) -> str:
                    if not isinstance(self, str):
                        raise TypeError(f"descriptor 'format_map' requires a 'str' object but received a '{type(self).__name__}'")
                    return _SafeFormatter().vformat(self, (), mapping)
                return _type_str_format_map

    if default is _GETATTR_SENTINEL:
        val = getattr(obj, name)
    else:
        val = getattr(obj, name, default)

    return _maybe_wrap_callable(val)


def nodunder_getattr(obj, name, default=_GETATTR_SENTINEL):
    return safe_getattr(obj, name, default)


def _nodunder_hasattr(obj: Any, name: Any) -> bool:
    if isinstance(name, str) and is_forbidden_dunder_attribute(name):
        raise InterpreterError(f"Forbidden access to dunder attribute: {name}")
    return hasattr(obj, name)


def _reject_shared_object_mutation(obj: Any) -> None:
    """Block assignment onto a module or a type.

    ``import numpy`` returns the live module (wrapping it SIGILLs).
    ``setattr(np, "array", ...)`` or ``list.append = ...`` would change every
    later cell and trusted action in this process. Instance assignment stays.
    """
    import types

    if isinstance(obj, (types.ModuleType, type)):
        raise InterpreterError("Cannot assign attributes on a module or a type")


def _guarded_setattr(obj: Any, name: str, value: Any) -> None:
    # Previously, _guarded_setattr did not check is_forbidden_dunder_attribute,
    # allowing setattr(obj, "__class__", ...) to bypass the dunder attribute guard.
    if is_forbidden_dunder_attribute(name):
        raise InterpreterError(f"Forbidden access to dunder attribute: {name}")
    _reject_shared_object_mutation(obj)
    setattr(obj, name, value)


def _reject_shared_object_deletion(obj: Any) -> None:
    import types

    if isinstance(obj, (types.ModuleType, type)):
        raise InterpreterError("Cannot delete attributes on a module or a type")


def _safe_attrgetter(*attrs: Any, authorized_imports: list[str] | None = None) -> Any:
    # C operator.attrgetter walks past factory checks in one step; walk segments in Python and check each hop.
    if not attrs:
        return operator.attrgetter()
    for attr in attrs:
        if not isinstance(attr, str):
            raise InterpreterError("attrgetter attribute name must be a string")
        for segment in attr.split("."):
            if is_forbidden_dunder_attribute(segment):
                raise InterpreterError(f"Forbidden access to dunder attribute: {segment}")

    def _resolve(obj: Any, attr: str) -> Any:
        cur = obj
        for segment in attr.split("."):
            cur = safe_getattr(cur, segment)
            _check_dangerous_value(cur, authorized_imports)
        return cur

    if len(attrs) == 1:
        return lambda obj: _resolve(obj, attrs[0])
    return lambda obj: tuple(_resolve(obj, attr) for attr in attrs)


def _safe_methodcaller(name: Any, *args: Any, **kwargs: Any) -> Any:
    # Use safe_getattr so methodcaller reaches the format wrapper and dunder checks.
    if not isinstance(name, str):
        raise InterpreterError("methodcaller method name must be a string")
    if is_forbidden_dunder_attribute(name):
        raise InterpreterError(f"Forbidden access to dunder attribute: {name}")

    def _caller(obj: Any) -> Any:
        func = safe_getattr(obj, name)
        return func(*args, **kwargs)

    return _caller


BASE_PYTHON_TOOLS = {
    "print": _sandboxed_print,
    "isinstance": isinstance,
    "range": range,
    "float": float,
    "int": int,
    "bool": bool,
    "str": str,
    "repr": repr,
    "set": set,
    "list": list,
    "dict": dict,
    "tuple": tuple,
    "round": round,
    # Bare math aliases removed so scripts can bind log, sqrt, etc. like real Python; math is auto-imported by the sandbox.
    "pow": pow,
    "len": len,
    "sum": sum,
    "max": max,
    "min": min,
    "abs": abs,
    "enumerate": enumerate,
    "zip": zip,
    "reversed": reversed,
    "sorted": sorted,
    "all": all,
    "any": any,
    "map": map,
    "filter": filter,
    "ord": ord,
    "chr": chr,
    "next": next,
    "iter": iter,
    "divmod": divmod,
    "callable": callable,
    "getattr": nodunder_getattr,
    "hasattr": _nodunder_hasattr,
    "setattr": _guarded_setattr,
    "issubclass": issubclass,
    "type": type,
    "complex": complex,
}

# The root gate checks only the first name component, so dotted entries like
# concurrent.interpreters and concurrent.futures.interpreter cannot sit in
# GATED_ROOTS without blocking concurrent.futures.ThreadPoolExecutor.
# _check_dangerous_value checks these through _is_module_authorized(mod) instead of
# extras_roots so an extra like concurrent.futures.thread does not open them.
_DANGEROUS_CALLABLE_DOTTED = tuple(m for m in DANGEROUS_MODULES if "." in m)
_DANGEROUS_BUILTIN_FUNCTIONS = frozenset({
    "breakpoint",
    "compile",
    "delattr",
    "dir",
    "eval",
    "exec",
    "globals",
    "locals",
    "setattr",
    "vars",
    "__import__",
})
# addaudithook and setrecursionlimit change the whole worker, which other workbooks share.
# _settraceallthreads and _setprofileallthreads trace every thread in the worker, _dump_tracelets
# writes a file, _clear_type_descriptors alters shared types, and remote_exec (Python 3.14) runs
# a file, outside the sandbox, in any process given by pid, the worker included.
_DANGEROUS_SYS_FUNCTIONS = frozenset({
    "_getframe", "_current_frames", "settrace", "setprofile", "addaudithook", "setrecursionlimit",
    "remote_exec", "_settraceallthreads", "_setprofileallthreads", "_dump_tracelets",
    "_clear_type_descriptors",
})
# These install the same hooks as their sys namesakes, for every thread the worker starts later. A hook that a script
# leaves behind would end the threads of later runs, so whatever opens the sys functions opens these too.
_DANGEROUS_THREADING_FUNCTIONS = frozenset({
    "settrace", "setprofile", "settrace_all_threads", "setprofile_all_threads",
})
# The scan functions hand out any object in the worker (the records of the sandbox itself included),
# and set_debug changes process-wide GC flags (DEBUG_SAVEALL keeps every cyclic object in gc.garbage).
_DANGEROUS_GC_FUNCTIONS = frozenset({"get_objects", "get_referrers", "get_referents", "set_debug"})
# Calling these constructs a code, function or cell object, and C code such as map can call them unguarded.
_DANGEROUS_TYPE_OBJECTS = (CodeType, FunctionType, FrameType, CellType, TracebackType)
_PROCESS_CALLABLE_NAMES = frozenset({
    "create_subprocess_exec", "create_subprocess_shell", "subprocess_exec", "subprocess_shell", "ProcessPoolExecutor",
})
# asyncio entry points that open a socket through asyncio's own globals.
_NETWORK_CALLABLE_NAMES = frozenset({
    "open_connection",
    "start_server",
    "open_unix_connection",
    "start_unix_server",
    "create_connection",
    "create_server",
    "create_datagram_endpoint",
    "create_unix_connection",
    "create_unix_server",
    "sock_connect",
    "sock_accept",
    "sock_recv",
    "sock_sendall",
    "sock_sendto",
    "sock_recvfrom",
    "getaddrinfo",
    "getnameinfo",
})
# os.path.* metadata probes (no file content); allowed without the files sandbox flag.
_PATH_METADATA_MODULE_ROOTS = frozenset({"genericpath", "ntpath", "posixpath"})
_PATH_METADATA_FUNCTION_NAMES = frozenset(
    {"exists", "isfile", "isdir", "islink", "lexists", "commonpath"}
)
_OS_PATH_METADATA_IDS: frozenset[int] | None = None


def _get_os_path_metadata_ids() -> frozenset[int]:
    """``os.path.*`` metadata callables by object identity (Windows binds ``nt._path_*``)."""
    global _OS_PATH_METADATA_IDS
    if _OS_PATH_METADATA_IDS is None:
        import os.path as _osp

        ids: set[int] = set()
        for name in _PATH_METADATA_FUNCTION_NAMES:
            fn = getattr(_osp, name, None)
            if callable(fn):
                ids.add(id(fn))
        _OS_PATH_METADATA_IDS = frozenset(ids)
    return _OS_PATH_METADATA_IDS


def _is_path_metadata_callable(module_root: str, fn_name: str) -> bool:
    if module_root not in _PATH_METADATA_MODULE_ROOTS:
        return False
    if fn_name in _PATH_METADATA_FUNCTION_NAMES:
        return True
    # Windows CPython exposes ntpath helpers as _path_exists, _path_isfile, ...
    if fn_name.startswith("_path_"):
        return fn_name[len("_path_") :] in _PATH_METADATA_FUNCTION_NAMES
    return False


def _extras_roots(policy: SandboxPolicy | Policy, authorized_imports: Sequence[str] | None) -> set[str]:
    roots = {entry.split(".", 1)[0] for entry in (*(authorized_imports or ()), *policy.extras)}
    return roots | {f"_{root}" for root in roots}


def _check_dangerous_value(val: Any, authorized_imports: list[str] | None = None) -> None:
    if isinstance(val, ModuleType):
        policy = active_policy()
        extras_roots = _extras_roots(policy, authorized_imports)
        open_roots = policy.relaxed_roots | extras_roots
        if val.__name__ == "os" and not isinstance(val, _FileOsProxy) and "os" not in open_roots:
            raise InterpreterError(f"Forbidden access to module: {val.__name__}")
        if val.__name__ == "sys.monitoring" and "sys" not in extras_roots:
            raise InterpreterError(f"Forbidden access to module: {val.__name__}")
        if not _is_module_authorized(val.__name__, authorized_imports):
            raise InterpreterError(f"Forbidden access to module: {val.__name__}")
    elif callable(val):
        if any(val is cls for cls in _DANGEROUS_TYPE_OBJECTS):
            raise InterpreterError(f"Forbidden access to type: {val.__name__}")
        mod = getattr(val, "__module__", None)
        fn_name = getattr(val, "__name__", "")
        if mod == active_policy.__module__:
            # These decide what the gates allow, so a script may not hold them, whichever library handed them over.
            raise InterpreterError(f"Forbidden access to function: {fn_name}")
        if mod:
            root = mod.split(".")[0]
            policy = active_policy()
            extras_roots = _extras_roots(policy, authorized_imports)
            open_roots = policy.relaxed_roots | extras_roots
            if id(val) in _get_os_path_metadata_ids():
                return
            if _is_path_metadata_callable(root, fn_name):
                return
            if root in GATED_ROOTS:
                # os file functions are posix callables, hence the id set.
                if (
                    root not in open_roots
                    and id(val) not in get_file_os_proxy(files=policy.files)[1]
                ):
                    raise InterpreterError(f"Forbidden access to function: {fn_name}")
            elif any(mod == entry or mod.startswith(entry + ".") for entry in _DANGEROUS_CALLABLE_DOTTED):
                if not _is_module_authorized(mod, authorized_imports):
                    raise InterpreterError(f"Forbidden access to function: {fn_name}")
            if root == "builtins" and fn_name in _DANGEROUS_BUILTIN_FUNCTIONS:
                if "builtins" not in extras_roots:
                    raise InterpreterError(f"Forbidden access to function: {fn_name}")
            if (root == "sys" and fn_name in _DANGEROUS_SYS_FUNCTIONS) or (
                root == "threading" and fn_name in _DANGEROUS_THREADING_FUNCTIONS
            ):
                if "sys" not in extras_roots:
                    raise InterpreterError(f"Forbidden access to function: {fn_name}")
            if root == "gc" and fn_name in _DANGEROUS_GC_FUNCTIONS:
                if "gc" not in extras_roots:
                    raise InterpreterError(f"Forbidden access to function: {fn_name}")

            if open_roots.isdisjoint(("os", "subprocess", "multiprocessing", "pty")):
                # webbrowser spawns a browser process through its own subprocess import.
                if fn_name in _PROCESS_CALLABLE_NAMES or mod.startswith("concurrent.futures.process") or root == "webbrowser":
                    raise InterpreterError(f"Forbidden access to function: {fn_name}")
            if open_roots.isdisjoint(("socket", "asyncio")):
                if mod.startswith("asyncio.") and fn_name in _NETWORK_CALLABLE_NAMES:
                    raise InterpreterError(f"Forbidden access to function: {fn_name}")


_SAFE_RESULT_TYPES = frozenset({
    type(None),
    bool,
    int,
    float,
    complex,
    str,
    bytes,
    range,
})


def check_safer_result(result: Any, authorized_imports: list[str] | None = None) -> None:
    """
    Checks if a result is safer according to authorized imports.

    Args:
        result (Any): The result to check.
        authorized_imports (list[str]): List of authorized imports.

    Raises:
        InterpreterError: If the result is not safe
    """
    if type(result) in _SAFE_RESULT_TYPES:
        return
    if result is operator.attrgetter or result is operator.methodcaller:
        raise InterpreterError(f"Forbidden access to operator dispatch type: {getattr(result, '__name__', '')}")
    if result is sys.modules:
        # ``check_new`` in ``_guards`` returns a read-only view; this catches direct callers such as ``check_named_module`` (e.g. ``mock.patch.dict('sys.modules', ...)``).
        raise InterpreterError("Forbidden access to sys.modules")
    if isinstance(result, (importlib.machinery.ModuleSpec, importlib.abc.Loader)):
        raise InterpreterError(f"Forbidden access to module loader/spec: {type(result).__name__}")
    elif isinstance(result, dict) and isinstance(result.get("__spec__"), importlib.machinery.ModuleSpec):
        raise InterpreterError(f"Forbidden access to module namespace: {result.get('__name__', '')}")
    _check_dangerous_value(result, authorized_imports)


# The timeout subclasses BaseException so a script's `except Exception` cannot swallow it.
class ExecutionTimeoutError(BaseException):
    """Exception raised when code execution exceeds the maximum allowed time."""

    # WriterAgent local patch (2026-11): user frames where time ran out; set by the engine.
    user_traceback: str = ""


# WriterAgent local patch (2026-11): errors that get user frames; host stops stay out.
_TRACED_ERRORS = (Exception, ExecutionTimeoutError)


def timeout(timeout_seconds: Any, on_thread: Callable[[Callable[[], Any], int], Any]):
    """Decorator to limit execution time with SIGALRM, whose handler unwinds the main thread's stack.

    SIGALRM does not exist on Windows and can only be handled on the main thread. Without it the call
    is handed to *on_thread* (``Runner.call_on_thread``) as a function without arguments and the seconds it may take.
    """
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds < 1:
        raise TypeError("executor timeout_seconds must be a whole number of seconds >= 1")

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # Executing matplotlib or other non-thread-safe compiled C-extensions
            # inside a ThreadPoolExecutor thread crashes (SIGILL). On the main
            # thread, signal.alarm runs the cell on that thread. Fall back to a
            # thread only when alarm cannot be installed.
            import signal
            import time

            start_time = time.monotonic()

            def sigalrm_handler(signum, frame):
                # WriterAgent local patch (2026-11): the engine's deadline check (_guards.py) can raise
                # this timeout first. Raising again while that error is being handled would replace it and lose
                # its user_traceback, so the alarm is dropped instead.
                # Not isinstance: for another type it reads ``handled.__class__``, and an error from a
                # ``__getattribute__`` of the script would replace the timeout.
                handled = sys.exc_info()[1]
                if handled is not None and issubclass(type(handled), ExecutionTimeoutError):
                    return
                raise ExecutionTimeoutError(
                    f"Code execution exceeded the maximum execution time of {timeout_seconds} seconds"
                )

            try:
                old_handler = signal.signal(signal.SIGALRM, sigalrm_handler)
                try:
                    previous_alarm = signal.alarm(timeout_seconds)
                    # If an outer alarm was already active and sooner than timeout_seconds,
                    # keep the sooner deadline so the inner call cannot extend the budget.
                    if 0 < previous_alarm < timeout_seconds:
                        signal.alarm(previous_alarm)
                except BaseException:
                    # Restore SIGALRM handler and cancel alarm on any arming failure, not only ValueError/AttributeError.
                    signal.signal(signal.SIGALRM, old_handler)
                    signal.alarm(0)
                    raise
            except (ValueError, AttributeError):
                # SIGALRM cannot be installed (e.g. not the main thread, or on Windows). The fallback runs after this
                # block: a timeout raised inside it would carry this error as its ``__context__``.
                pass
            else:
                try:
                    return func(*args, **kwargs)
                finally:
                    # WriterAgent local patch (2026-11): cancel the alarm before restoring the old handler. Otherwise an
                    # alarm expiring between the two runs under the old handler, and SIG_DFL there kills the process.
                    signal.alarm(0)
                    elapsed = time.monotonic() - start_time
                    signal.signal(signal.SIGALRM, old_handler)
                    if previous_alarm > 0:
                        # Tip: re-arm the outer alarm with its remaining time under the previous handler; never drop it.
                        remaining = previous_alarm - elapsed
                        if remaining > 0:
                            signal.setitimer(signal.ITIMER_REAL, remaining)
                        else:
                            signal.setitimer(signal.ITIMER_REAL, 1e-6)

            return on_thread(functools.partial(func, *args, **kwargs), timeout_seconds)

        return wrapper

    return decorator


def check_import_authorized(import_to_check: str, authorized_imports: Sequence[str]) -> bool:
    """Whether a script may import *import_to_check*. Every import question of the engine comes here.

    The policy's own rule answers, so an application's host rule has no say over a public ``Executor``.
    """
    if not import_to_check or is_own_module(import_to_check):
        return False
    policy = active_policy()
    if isinstance(policy, Policy):
        return policy.allows(import_to_check)
    return active_host().import_authorized(import_to_check, authorized_imports, None)


def _is_module_authorized(name: str, authorized_imports: list[str] | None = None) -> bool:
    if check_import_authorized(name, authorized_imports or []):
        return True
    alias = active_host().module_alias(name)
    return alias is not None and check_import_authorized(alias, authorized_imports or [])


# Library functions that import a module and reach into it by name, and the parameter with the name:
# (module, qualified name) -> parameter. The modules other than ``pkgutil`` are in ``DANGEROUS_MODULES``, so their
# entries matter only to a script whose policy opens the module.
_BY_NAME_FUNCTIONS = {
    ("logging.config", "BaseConfigurator.resolve"): "s",
    ("pkgutil", "resolve_name"): "name",
    ("pydoc", "locate"): "path",
    ("pydoc", "resolve"): "thing",
    ("pydoc", "safeimport"): "path",
    ("unittest.mock", "_patch_dict"): "in_dict",
    ("unittest.mock", "_patch_multiple"): "target",
    ("unittest.mock", "patch"): "target",
}


def by_name_parameter(func: Any) -> str | None:
    """The parameter of *func* that names what it looks up, or None when *func* is no by-name function."""
    return _BY_NAME_FUNCTIONS.get((getattr(func, "__module__", None), getattr(func, "__qualname__", None)))


def _is_submodule(name: str) -> bool:
    """Whether the package in front of the last dot, which this imports, has a module *name*."""
    try:
        return importlib.util.find_spec(name) is not None
    except ImportError:
        return False  # what is in front of the dot is no package


def check_named_module(func: Any, parameter: str, args: Sequence[Any], kwargs: dict[str, Any], authorized_imports: list[str] | None = None) -> None:
    """Refuse a call of a by-name function whose name leads into a module the script may not import."""
    name = inspect.signature(func).bind_partial(*args, **kwargs).arguments.get(parameter)
    if not isinstance(name, str):
        return
    path = str.partition(name, ":")[0]
    # The allowed module is the longest allowed part of the name. The part after it may be a member of that module, but
    # not a submodule, because a submodule that is not allowed itself is blocked.
    member = ""
    while path and not _is_module_authorized(path, authorized_imports):
        if path in sys.modules or "." not in path:
            raise InterpreterError(f"Forbidden access to module: {path}")
        member, path = path, path.rpartition(".")[0]
    if member and _is_submodule(member):
        raise InterpreterError(f"Forbidden access to module: {member}")
    if func.__module__ == "unittest.mock":
        # A patcher changes the object it finds and does not hand it over, so no later check sees a blocked module
        # that an allowed one holds (``inspect.importlib``). ``patch`` changes the owner of the last part.
        owner = name.rpartition(".")[0] if func.__name__ == "patch" else name
        if owner:
            check_safer_result(pkgutil.resolve_name(owner), authorized_imports)


def _reject_pandas_expression_internals(func: Any) -> None:
    if _is_pandas_expression_internal(func):
        raise InterpreterError(f"Forbidden call to {func.__module__}.{getattr(func, '__name__', '')}")


_PATH_MUTATOR_NAMES = frozenset({
    "write_text",
    "write_bytes",
    "touch",
    "mkdir",
    "unlink",
    "rename",
    "replace",
    "rmdir",
    "symlink_to",
    "hardlink_to",
    "chmod",
    "lchmod",
})
_PATH_READ_NAMES = frozenset({
    "read_text",
    "read_bytes",
    "open",
    "iterdir",
    "glob",
    "rglob",
    "walk",
    "readlink",
    "stat",
    "lstat",
    "owner",
    "group",
})
_OPEN_CALL_NAMES = frozenset({"open", "FileIO", "open_code"})
_OPEN_CALL_MODULES = frozenset({"_io", "io", "codecs", "_pyio"})

_GLOB_READ_NAMES = frozenset({"glob", "iglob", "glob0", "glob1"})
_FILEINPUT_READ_NAMES = frozenset({"input", "FileInput"})
_LINECACHE_READ_NAMES = frozenset({"getline", "getlines", "updatecache"})
_GZIP_CALL_NAMES = frozenset({"open", "GzipFile"})
_BZ2_CALL_NAMES = frozenset({"open", "BZ2File"})
_LZMA_CALL_NAMES = frozenset({"open", "LZMAFile"})
_ZIPFILE_CALL_NAMES = frozenset({"ZipFile", "PyZipFile", "Path", "is_zipfile"})
_TARFILE_CALL_NAMES = frozenset({"open", "TarFile", "is_tarfile"})


def _file_access_allowed() -> bool:
    return active_policy().files


def _file_io_kind(func: Any) -> str | None:
    orig = inspect.unwrap(func)
    module = getattr(orig, "__module__", "") or ""
    name = getattr(orig, "__name__", "") or ""
    objclass = getattr(orig, "__objclass__", None)
    objclass_module = getattr(objclass, "__module__", "") or ""

    if module == "pathlib" or module.startswith("pathlib.") or objclass_module == "pathlib" or objclass_module.startswith("pathlib."):
        if name in _PATH_MUTATOR_NAMES:
            return "mutate"
        if name in _PATH_READ_NAMES:
            return "read"
        return None

    io_module = module in _OPEN_CALL_MODULES or objclass_module in _OPEN_CALL_MODULES
    if io_module and (name in _OPEN_CALL_NAMES or getattr(orig, "__qualname__", "") == "FileIO.__init__"):
        return "open"

    if module == "glob" and name in _GLOB_READ_NAMES:
        return "read"

    if module == "fileinput" and name in _FILEINPUT_READ_NAMES:
        return "read"

    if module == "linecache" and name in _LINECACHE_READ_NAMES:
        return "read"

    if (module == "logging" or module.startswith("logging.")) and name.endswith("FileHandler"):
        return "read"

    if module == "logging" and name == "basicConfig":
        return "basicConfig"

    if (module == "gzip" or module.startswith("gzip.")) and name in _GZIP_CALL_NAMES:
        return "path-or-buffer"

    if (module in ("bz2", "_bz2") or module.startswith(("bz2.", "_bz2."))) and name in _BZ2_CALL_NAMES:
        return "path-or-buffer"

    if (module in ("lzma", "_lzma") or module.startswith(("lzma.", "_lzma."))) and name in _LZMA_CALL_NAMES:
        return "path-or-buffer"

    if (module == "zipfile" or module.startswith("zipfile.")) and name in _ZIPFILE_CALL_NAMES:
        return "path-or-buffer"

    if (module == "tarfile" or module.startswith("tarfile.")) and name in _TARFILE_CALL_NAMES:
        return "path-or-buffer"

    if module == "tokenize" and name == "open":
        return "open"

    if module == "configparser" and name == "read":
        return "read"

    if (module in ("dbm", "_gdbm", "_dbm") or module.startswith("dbm.")) and name == "open":
        return "open"

    return None


def _is_path_target(val: Any) -> bool:
    return isinstance(val, (str, bytes, os.PathLike))


def _opens_filesystem_path(func: Any, args: Sequence[Any], kwargs: dict[str, Any]) -> bool:
    orig = inspect.unwrap(func)
    try:
        sig = inspect.signature(orig)
        bound = sig.bind_partial(*args, **kwargs)
        if bound.arguments.get("fileobj") is not None:
            return False
        for param in ("filename", "file", "name", "root"):
            if param in bound.arguments and _is_path_target(bound.arguments[param]):
                return True
    except (TypeError, ValueError):
        if kwargs.get("fileobj") is not None:
            return False
    return bool(args and _is_path_target(args[0]))


def _reject_sandboxed_file_io(func: Any, args: Sequence[Any], kwargs: dict[str, Any]) -> None:
    # The import blocklist only names shutil, tempfile, and sqlite3, so io.open,
    # Path.read_text, and glob.glob reach the real filesystem unless this gate runs.
    kind = _file_io_kind(func)
    if kind is None or _file_access_allowed():
        return
    if kind == "path-or-buffer" and not _opens_filesystem_path(func, args, kwargs):
        return
    if kind == "basicConfig" and not _is_path_target(kwargs.get("filename")):
        return
    name = getattr(inspect.unwrap(func), "__name__", func)
    raise InterpreterError(f"Forbidden access to function: {name}")


def _close_match_hint(needle: str, candidates: Any, *, label: str = "names") -> str:
    """Error-message hint only — never substitute or resolve via fuzzy match."""
    str_candidates = [c for c in candidates if isinstance(c, str)]
    close_matches = difflib.get_close_matches(needle, str_candidates)
    if not close_matches:
        return ""
    return f". Maybe you meant one of these {label} instead: {close_matches}"


_REAL_MODULES: dict[int, ModuleType] = {}


class _DelegatingSafeModule(ModuleType):
    """ModuleType wrapper exposing safe overrides while delegating attributes without scanning dir()."""

    def __init__(self, real_module: ModuleType, authorized_imports: list[str] | None = None):
        super().__init__(real_module.__name__, getattr(real_module, "__doc__", None))
        _REAL_MODULES[id(self)] = real_module
        imports = authorized_imports
        if real_module.__name__ == "operator":
            self.attrgetter = lambda *attrs: _safe_attrgetter(
                *attrs, authorized_imports=imports
            )
            self.methodcaller = _safe_methodcaller
        elif real_module.__name__ == "string":
            self.Formatter = _SafeFormatter

    def __dir__(self) -> list[str]:
        real = _REAL_MODULES.get(id(self))
        names = set(super().__dir__())
        if real is not None:
            names.update(dir(real))
        return sorted(names)

    def __getattribute__(self, name: str) -> Any:
        if name.startswith("_") and not (name.startswith("__") and name.endswith("__")):
            raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")
        return super().__getattribute__(name)

    def __getattr__(self, name: str) -> Any:
        real = _REAL_MODULES.get(id(self))
        if real is None:
            raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")
        # Tip: delegate __all__ so star-imports can discover exported names.
        if name == "__all__":
            return getattr(real, name)
        if name.startswith("_"):
            raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")
        return getattr(real, name)


_FILE_OS_NAMES_SET: set[str] = set()


class _FileOsProxy(ModuleType):
    """Proxy os module exposing only allowlisted file operations."""

    def __init__(self, real_os_module: ModuleType) -> None:
        super().__init__("os", getattr(real_os_module, "__doc__", None))
        for name in FILE_OS_NAMES:
            if hasattr(real_os_module, name):
                val = getattr(real_os_module, name)
                _FILE_OS_NAMES_SET.add(name)
                setattr(self, name, val)

    def __dir__(self) -> list[str]:
        return sorted(_FILE_OS_NAMES_SET)

    def __getattribute__(self, name: str) -> Any:
        if name.startswith("_") and not (name.startswith("__") and name.endswith("__")):
            raise AttributeError(f"module 'os' has no attribute {name!r}")
        return super().__getattribute__(name)

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(f"module 'os' has no attribute {name!r}")


_FILE_OS_PROXY: _FileOsProxy | None = None
_FILE_OS_READ_IDS: frozenset[int] | None = None
_FILE_OS_FILE_READ_IDS: frozenset[int] | None = None
_FILE_OS_WRITE_IDS: frozenset[int] | None = None


def get_file_os_proxy(files: bool = True) -> tuple[_FileOsProxy, frozenset[int]]:
    global _FILE_OS_PROXY, _FILE_OS_READ_IDS, _FILE_OS_FILE_READ_IDS, _FILE_OS_WRITE_IDS
    if _FILE_OS_PROXY is None:
        import os as _real_os

        proxy = _FileOsProxy(_real_os)
        read_ids: set[int] = set()
        for name in FILE_OS_READ_NAMES:
            val = getattr(proxy, name, None)
            if callable(val):
                read_ids.add(id(val))
        file_read_ids: set[int] = set()
        for name in FILE_OS_FILE_READ_NAMES:
            val = getattr(proxy, name, None)
            if callable(val):
                file_read_ids.add(id(val))
        write_ids: set[int] = set()
        for name in FILE_OS_WRITE_NAMES:
            val = getattr(proxy, name, None)
            if callable(val):
                write_ids.add(id(val))
        _FILE_OS_PROXY = proxy
        _FILE_OS_READ_IDS = frozenset(read_ids)
        _FILE_OS_FILE_READ_IDS = frozenset(file_read_ids)
        _FILE_OS_WRITE_IDS = frozenset(write_ids)
    assert _FILE_OS_PROXY is not None
    assert _FILE_OS_READ_IDS is not None
    assert _FILE_OS_FILE_READ_IDS is not None
    assert _FILE_OS_WRITE_IDS is not None
    ids = (_FILE_OS_READ_IDS | _FILE_OS_FILE_READ_IDS | _FILE_OS_WRITE_IDS) if files else _FILE_OS_READ_IDS
    return _FILE_OS_PROXY, ids


_SAFE_MODULE_CACHE: dict[tuple[int, tuple[str, ...]], _DelegatingSafeModule] = {}


def get_safe_module(raw_module: Any, authorized_imports: list[str] | None = None) -> Any:
    """Return raw module, safe delegating wrapper for operator/string, or empty module for dangerous modules."""
    if not isinstance(raw_module, ModuleType):
        return raw_module

    name = getattr(raw_module, "__name__", "") or ""
    root = name.split(".", 1)[0]
    policy = active_policy()
    relaxed_roots = policy.relaxed_roots

    if name == "os" and root not in relaxed_roots:
        proxy, _ = get_file_os_proxy(files=policy.files)
        return proxy

    if root in relaxed_roots:
        return raw_module

    if not _is_module_authorized(name, authorized_imports):
        return ModuleType(name)

    if name in ("operator", "string"):
        # Tip: cache one wrapper per (module, policy) to avoid cross-session leaks and unbounded growth.
        # Cache safe module wrappers by (module id, authorized_imports tuple)—shared wrappers must not mutate policy.
        cache_key = (id(raw_module), tuple(authorized_imports or ()))
        wrapper = _SAFE_MODULE_CACHE.get(cache_key)
        if wrapper is None:
            wrapper = _DelegatingSafeModule(raw_module, authorized_imports=authorized_imports)
            _SAFE_MODULE_CACHE[cache_key] = wrapper
        return wrapper

    return raw_module


_IMPORT_WARNING_FILTERS: list[Any] = []


def clear_import_warning_filters() -> None:
    _IMPORT_WARNING_FILTERS.clear()


def import_warning_filters() -> list[Any]:
    return list(_IMPORT_WARNING_FILTERS)


_DECOUPLED_MPL_RCPARAMS: Any = None


def decouple_mpl_rcparams_lists(mpl_mod: Any) -> None:
    """Give ``matplotlib.rcParams`` its own copies of list values shared with ``rcParamsOrig`` or ``rcParamsDefault``.

    matplotlib aliases list-valued defaults across all three dicts, so an
    in-place edit such as ``rcParams['figure.figsize'][0] = 99`` would
    otherwise overwrite ``rcParamsOrig`` and ``rcParamsDefault`` too.
    Runs once per ``rcParams`` object.
    """
    global _DECOUPLED_MPL_RCPARAMS
    params = mpl_mod.rcParams
    if params is _DECOUPLED_MPL_RCPARAMS:
        return
    orig = mpl_mod.rcParamsOrig
    defaults = mpl_mod.rcParamsDefault
    for key, val in list(dict.items(params)):
        if isinstance(val, list) and (val is orig.get(key) or val is defaults.get(key)):
            # dict.__setitem__ avoids re-validating defaults and preserves the original list objects.
            dict.__setitem__(params, key, list(val))
    _DECOUPLED_MPL_RCPARAMS = params


def record_import_warning_filters(do_import: Callable[[], Any]) -> Any:
    """Record warning filters installed while importing a module through the script gate.

    A library first imported lazily inside a host helper does not pass through this gate.
    Also decouples list-valued ``matplotlib.rcParams`` once per ``rcParams`` object
    after matplotlib is loaded.
    """
    # Hold the pre-import tuples alive so CPython cannot reuse their ids during the import.
    before = list(warnings.filters)
    before_ids = {id(item) for item in before}
    try:
        return do_import()
    finally:
        added = [item for item in warnings.filters if id(item) not in before_ids]
        if added:
            _IMPORT_WARNING_FILTERS[:0] = added
        mpl_mod = sys.modules.get("matplotlib")
        if mpl_mod is not None and mpl_mod.rcParams is not _DECOUPLED_MPL_RCPARAMS:
            decouple_mpl_rcparams_lists(mpl_mod)


def evaluate_import(
    expression: ast.Import | ast.ImportFrom,
    state: dict[str, Any],
    authorized_imports: list[str],
    static_tools: dict[str, Callable] | None = None,
) -> None:
    tools = static_tools if static_tools is not None else {}

    if isinstance(expression, ast.Import):
        for alias in expression.names:
            if not check_import_authorized(alias.name, authorized_imports):
                # Raise ImportError before loading so optional-import fallbacks run; do not echo authorized_imports (leaks duckdb paths).
                raise ImportError(f"Import of {alias.name} is not allowed.", name=alias.name)
            raw_leaf = record_import_warning_filters(lambda name=alias.name: import_module(name))
            if alias.asname:
                target_name = alias.asname
                if target_name in tools:
                    raise InterpreterError(
                        f"Cannot assign to name '{target_name}': doing this would erase the existing tool!"
                    )
                state[target_name] = get_safe_module(raw_leaf, authorized_imports)
            else:
                top_name = alias.name.split(".", 1)[0]
                if top_name in tools:
                    raise InterpreterError(
                        f"Cannot assign to name '{top_name}': doing this would erase the existing tool!"
                    )
                state[top_name] = get_safe_module(sys.modules[top_name], authorized_imports)
        return None
    elif isinstance(expression, ast.ImportFrom):
        if expression.level != 0 or expression.module is None:
            raise InterpreterError("Relative imports are not allowed.")
        if check_import_authorized(expression.module, authorized_imports):
            module_name = expression.module
            fromlist = [alias.name for alias in expression.names]
            raw_module = record_import_warning_filters(
                lambda: __import__(module_name, fromlist=fromlist)
            )
            module = get_safe_module(raw_module, authorized_imports)
            if expression.names[0].name == "*":  # Handle "from module import *"
                if hasattr(module, "__all__"):  # If module has __all__, import only those names
                    for name in module.__all__:
                        if is_forbidden_dunder_attribute(name):
                            raise InterpreterError(f"Forbidden access to dunder attribute: {name}")
                        if name in tools:
                            # Silently skip names in static_tools (overridable or not)
                            continue
                        val = safe_getattr(module, name)
                        if isinstance(val, ModuleType):
                            val = get_safe_module(val, authorized_imports)
                        _check_dangerous_value(val, authorized_imports)
                        state[name] = val
                else:  # If no __all__, import all public names (those not starting with '_')
                    for name in dir(module):
                        if not name.startswith("_"):
                            if name in tools:
                                # Silently skip names in static_tools (overridable or not)
                                continue
                            val = safe_getattr(module, name)
                            if isinstance(val, ModuleType):
                                val = get_safe_module(val, authorized_imports)
                            _check_dangerous_value(val, authorized_imports)
                            state[name] = val
            else:  # regular from imports
                sentinel = object()
                for alias in expression.names:
                    target_name = alias.asname or alias.name
                    if target_name in tools:
                        raise InterpreterError(
                            f"Cannot assign to name '{target_name}': doing this would erase the existing tool!"
                        )
                    val = nodunder_getattr(module, alias.name, sentinel)
                    if val is sentinel:
                        raise ImportError(f"cannot import name {alias.name!r} from {expression.module!r}", name=expression.module)
                    if isinstance(val, ModuleType):
                        val = get_safe_module(val, authorized_imports)
                    _check_dangerous_value(val, authorized_imports)
                    state[target_name] = val
        else:
            # Raise ImportError before loading so optional-import fallbacks run; do not echo authorized_imports (leaks duckdb paths).
            raise ImportError(f"Import from {expression.module} is not allowed.", name=expression.module)
        return None


# The statement and expression node types a script may use. validate_sandbox_ast in
# _validate.py refuses every other one, so syntax that a later
# Python version adds is refused until it is listed here.
BASE_SYNTAX: frozenset[type[ast.AST]] = frozenset({
    ast.Assign,
    ast.AnnAssign,
    ast.AugAssign,
    ast.Call,
    ast.Constant,
    ast.Tuple,
    ast.GeneratorExp,
    ast.ListComp,
    ast.DictComp,
    ast.SetComp,
    ast.UnaryOp,
    ast.Starred,
    ast.BoolOp,
    ast.Break,
    ast.Continue,
    ast.BinOp,
    ast.Compare,
    ast.Lambda,
    ast.FunctionDef,
    ast.Dict,
    ast.Expr,
    ast.For,
    ast.FormattedValue,
    ast.If,
    ast.JoinedStr,
    ast.List,
    ast.Name,
    ast.Subscript,
    ast.IfExp,
    ast.Attribute,
    ast.Slice,
    ast.While,
    ast.Import,
    ast.ImportFrom,
    ast.ClassDef,
    ast.Try,
    ast.Raise,
    ast.Assert,
    ast.With,
    ast.Set,
    ast.Return,
    ast.Pass,
    ast.Delete,
})


@dataclass
class CodeOutput:
    output: Any
    logs: str
    is_final_answer: bool
