# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""The guards that a rewritten script calls where a value enters it.

They call the policy functions of ``_gates``; this module holds no policy of its own beyond what
compiled code adds (frames, code objects, the alarm). ``_rewrite`` places the guards and
``executor.Runner`` keeps one ``_Guards`` for each policy and set of tools.
"""

from __future__ import annotations

import ast
import builtins
import contextlib
import functools
import gc
import importlib.abc
import importlib.machinery
import itertools
import operator
import string
import sys
import types
import weakref
from collections import OrderedDict
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, NoReturn, final

from . import _gates
from ._gates import ExecutionTimeoutError, InterpreterError
from ._rewrite import _UNBINDABLE_NAMES, _Source
from .policy import Policy, active_policy, applied

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from .executor import Runner

# Tools whose result is a plain value, a container or an iterator over its arguments. A direct call
# needs no guard: items are checked when the script takes them out.
_DIRECT_TOOLS = frozenset({
    "abs", "all", "any", "bool", "callable", "chr", "complex", "divmod", "enumerate", "filter", "float",
    "hasattr", "int", "isinstance", "issubclass", "len", "list", "map", "ord", "print", "range", "repr",
    "round", "set", "sorted", "str", "tuple", "zip",
})
# The ones that call nothing they are given, so C code may call them with items that no guard has seen.
_PLAIN_FUNCTION_IDS = frozenset(id(_gates.BASE_PYTHON_TOOLS[name]) for name in _DIRECT_TOOLS - {"filter", "map", "sorted"})

_SAFE_TYPES = frozenset({
    type(None), bool, int, float, complex, str, bytes, range, tuple, set, frozenset, slice,
    type(Ellipsis), type(NotImplemented),
})
_PLAIN_OWNERS = (str, list, dict, set, frozenset, tuple, int, float, bytes, bool, complex)
_FORMAT_NAMES = ("format", "format_map")
# (owner type, method name) pairs that need no further check when called.
_PLAIN_METHODS = frozenset(
    (owner, name)
    for owner in _PLAIN_OWNERS
    for name in dir(owner)
    if not name.startswith("__") and not (owner is str and name in _FORMAT_NAMES)
)

# Changing the alarm or its handler would switch off the script's own time limit.
_ALARM_FUNCTIONS = frozenset({"alarm", "pthread_kill", "pthread_sigmask", "raise_signal", "setitimer", "siginterrupt", "signal"})

_MAX_VERDICTS = 4096

_BuiltinMethod = types.BuiltinMethodType


def _refuse(message: str) -> NoReturn:
    raise InterpreterError(message)


def _from_this_frame(func: Callable[..., Any]) -> Callable[..., Any]:
    """Call *func* from a frame with the normal builtins.

    NumPy's C file functions take ``open`` from the builtins of the calling Python frame
    (numpy/_core/src/common/npy_compat, npy_PyFile_OpenFile), and a script's builtins have none.
    """

    @functools.wraps(func)
    def call(*args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    return call


def _needs_normal_builtins(func: Any) -> bool:
    name = getattr(func, "__name__", "")
    if name == "fromfile":
        return getattr(func, "__module__", "") == "numpy"
    numpy: Any = sys.modules.get("numpy")
    if name != "tofile" or numpy is None:
        return False
    return func is numpy.ndarray.tofile or (type(func) is _BuiltinMethod and isinstance(func.__self__, numpy.ndarray))


def _is_module_level(value: Any) -> bool:
    """True when a module holds *value* under its own name, so keeping a reference to it costs nothing."""
    module = sys.modules.get(getattr(value, "__module__", None) or "")
    name = getattr(value, "__name__", None)
    return isinstance(name, str) and module is not None and vars(module).get(name) is value


@final
class _KeptItem:
    """The owner in ``owner[key] += value``. Reads are checked; *keep* records the stored value when last.

    A last plain assignment also stores into one, over an empty dict, as its final target to record its value.
    """

    __slots__ = ("_check", "_keep", "_owner")

    def __init__(self, owner: Any, check: Callable[[Any], Any], keep: Callable[[Any], Any] | None = None) -> None:
        self._owner = owner
        self._check = check
        self._keep = keep

    def __getitem__(self, key: Any) -> Any:
        return self._check(self._owner[key])

    def __setitem__(self, key: Any, value: Any) -> None:
        self._owner[key] = value
        if self._keep is not None:
            self._keep(value)


@final
class _KeptAttribute:
    """The owner in ``owner.name += value``. Reads are checked; *keep* records the stored value when last."""

    __slots__ = ("_kept",)
    _kept: tuple[Any, Callable[[Any], Any], Callable[[Any], Any] | None]  # pyright: ignore[reportUninitializedInstanceVariable]  (__init__ goes past __setattr__)

    def __init__(self, owner: Any, check: Callable[[Any], Any], keep: Callable[[Any], Any] | None = None) -> None:
        object.__setattr__(self, "_kept", (owner, check, keep))

    def __getattribute__(self, name: str) -> Any:
        owner, check, _keep = object.__getattribute__(self, "_kept")
        return check(getattr(owner, name))

    def __setattr__(self, name: str, value: Any) -> None:
        owner, _check, keep = object.__getattribute__(self, "_kept")
        setattr(owner, name, value)
        if keep is not None:
            keep(value)


@final
class _Managed:
    """A script's context manager, with the entered value checked.

    ``__exit__`` can suppress an ordinary error but not the time limit, a host stop or an exit.
    """

    __slots__ = ("_check", "_manager")

    def __init__(self, manager: Any, check: Callable[[Any], Any]) -> None:
        self._manager = manager
        self._check = check

    def __enter__(self) -> Any:
        return self._check(self._manager.__enter__())

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, trace: types.TracebackType | None) -> Any:
        if exc is None or isinstance(exc, Exception):
            return self._manager.__exit__(kind, exc, trace)
        # The error that ends the script is on its way and matters more than one from here.
        with contextlib.suppress(Exception):
            self._manager.__exit__(kind, exc, trace)
        return False


@final
class _ToolObject:
    """A tool that is an object, such as a smolagents ``Tool``: a call is checked, and every other attribute is the tool's.

    The slots have dunder names, which a script may not read, so it cannot take the tool out unchecked.
    """

    __slots__ = ("__checked__", "__tool__", "__weakref__")  # pyright: ignore[reportUninitializedInstanceVariable]  (__weakref__ is CPython's)

    def __init__(self, checked: Callable[..., Any], tool: Any) -> None:
        self.__checked__ = checked
        self.__tool__ = tool

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.__checked__(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__tool__, name)


_FUNCTION_TYPES = (types.FunctionType, types.BuiltinFunctionType, types.MethodType, functools.partial)
_WRAPPER_ASSIGNMENTS = frozenset(functools.WRAPPER_ASSIGNMENTS)


@final
class _Guards:
    """The guard functions for one policy, with the verdicts they remember.

    A verdict depends on the policy, so an instance is only used for the policy and tools it was
    built for (see ``Runner.guards_for``). It outlives the sessions that use it: what a verdict keeps
    alive is dropped at the end of the run (``Runner.end``), unless a module holds it anyway.
    """

    def __init__(self, static_tools: dict[str, Any], authorized_imports: list[str], run: Runner, engine_types: tuple[type, ...]) -> None:
        self._run = run
        self._engine_types = engine_types
        self._imports = authorized_imports
        self._static_tools = static_tools
        self.codes: OrderedDict[Any, types.CodeType] = OrderedDict()
        self._unchecked_tools: dict[int, Callable[..., Any]] = {}
        # id -> a wrapper made here. It is what the script holds already, and wrapping it again would give another object.
        self._adapted: weakref.WeakValueDictionary[int, Any] = weakref.WeakValueDictionary()
        self.table = self._make_guards()
        self.tool_names = frozenset(static_tools)
        self.direct = frozenset(name for name in _DIRECT_TOOLS if static_tools.get(name) is _gates.BASE_PYTHON_TOOLS[name]) | {"super"}
        self.tools = {
            name: tool if name in self.direct or isinstance(tool, type) else self._checked_tool(tool)
            for name, tool in static_tools.items()
        }
        if "map" in self.direct:
            self.tools["map"] = self.table["map"]
        self.builtins: dict[str, Any] = {
            "__build_class__": builtins.__build_class__,
            # C code imports through the ``__import__`` of the running frame's builtins (CPython import.c, PyImport_Import).
            "__import__": builtins.__import__,
            "super": super,
            **_gates.ERRORS,
        }

    # -- guards

    def _checked_tool(self, tool: Callable[..., Any]) -> Callable[..., Any]:
        """*tool* with its result checked, also when C code (``map``, ``sorted``) is what calls it."""
        check, callee, stop = self.table["check"], self.table["callee"], self.table["stop"]
        run = self._run

        @functools.wraps(tool)
        def checked(*args: Any, **kwargs: Any) -> Any:
            if run.expired():
                stop()
            return check(callee(tool)(*args, **kwargs))

        # ``inspect.unwrap`` reads this and would give C code or a script the unchecked tool.
        del checked.__wrapped__
        given: Callable[..., Any] = checked if isinstance(tool, _FUNCTION_TYPES) else _ToolObject(checked, tool)
        self._unchecked_tools[id(given)] = tool
        self._adapted[id(given)] = given
        return given

    def _make_guards(self) -> dict[str, Any]:
        # Closures over local names: every script step goes through these, and a local is the fastest lookup.
        run = self._run
        imports = self._imports
        static_tools = self._static_tools
        engine_types = self._engine_types
        policy = active_policy()
        extras_roots = _gates._extras_roots(policy, imports)
        opens_sys = "sys" in extras_roots
        opens_gc = "gc" in extras_roots

        def under_policy(func: Callable[..., Any], *args: Any) -> Any:
            """Call *func* under the ``Policy`` of these guards, also in a thread that the script started.

            Such a thread has an empty context, where the default policy asks the host's rule. File access
            in a thread of the script stays refused even under ``files=True``, because the file gate reads
            the thread's own policy.
            """
            if not isinstance(policy, Policy):
                return func(*args)
            with applied(policy):
                return func(*args)
        safe_types: set[type] = set(_SAFE_TYPES)
        methods: set[tuple[Any, ...]] = set(_PLAIN_METHODS)
        # The pairs for which reading the name from an instance always gives that same method: the type
        # defines it in C, looks attributes up in the usual way, and its instances have no ``__dict__``.
        fixed_methods: set[tuple[Any, ...]] = set(_PLAIN_METHODS)
        # id -> (object, what the script gets for it). Holding the object keeps the id from being reused.
        entered: dict[int, tuple[Any, Any]] = {}
        called: dict[int, tuple[Any, Any]] = {}
        # The same for a callable the script gets as it is, held weakly: ``df.iloc`` is a new object on every read
        # and holds its frame.
        entered_live: weakref.WeakValueDictionary[int, Any] = weakref.WeakValueDictionary()
        called_live: weakref.WeakValueDictionary[int, Any] = weakref.WeakValueDictionary()
        adapted = self._adapted
        unchecked_tools = self._unchecked_tools
        function_type, method_type, builtin_method = types.FunctionType, types.MethodType, _BuiltinMethod

        def remember(verdicts: dict[int, tuple[Any, Any]], value: Any, result: Any) -> None:
            if len(verdicts) >= _MAX_VERDICTS:
                # The alarm can stop this loop anywhere, so the replacements stay in place throughout.
                for known in list(verdicts):
                    if known not in replacements:
                        verdicts.pop(known, None)
            if not _is_module_level(value):
                run.note_verdict(functools.partial(verdicts.pop, id(value), None))
            verdicts[id(value)] = (value, result)

        def remember_callable(
            verdicts: dict[int, tuple[Any, Any]], live: weakref.WeakValueDictionary[int, Any], value: Any, result: Any
        ) -> None:
            if result is value and not _is_module_level(value):
                try:
                    live[id(value)] = value
                    return
                except TypeError:
                    pass  # its type has no weak references
            remember(verdicts, value, result)

        def hashes_normally(kind: type) -> bool:
            # A set of types runs the ``__hash__`` and ``__eq__`` of their metaclass, which can be the script's.
            meta: Any = type(kind)
            return meta.__hash__ is type.__hash__ and meta.__eq__ is type.__eq__

        def is_script_function(func: types.FunctionType) -> bool:
            # The test of ``_rewrite._source_of``, written out because every call of a script's function comes through here.
            consts = func.__code__.co_consts
            return bool(consts) and type(consts[-1]) is _Source

        def calls_script(value: Any) -> bool:
            """Whether *value* is an instance whose call only runs a function of a script, so it needs no check as a callable.

            That check reads ``__name__`` and more from the instance, where a script's ``__getattr__`` would answer
            and have its own ``self`` checked again, without end. What ``check_safer_result`` refuses for its
            type, such as a module or a loader, is still checked.
            """
            call = getattr(type(value), "__call__", None)
            return (
                type(call) is function_type
                and is_script_function(call)
                and not isinstance(value, (type, types.ModuleType, dict, importlib.machinery.ModuleSpec, importlib.abc.Loader))
            )

        def check(value: Any) -> Any:
            """The value the script may hold for *value*; raises InterpreterError when there is none."""
            return value if type(value) in safe_types else check_new(value)

        def check_new(value: Any) -> Any:
            kind: Any = type(value)
            if kind is list:
                # What the import system or garbage collector reads. These are found by identity, whichever object or function handed them over.
                if value is sys.path and not opens_sys:
                    return tuple(value)
                if value is sys.meta_path or value is sys.path_hooks:
                    _refuse(f"Forbidden access to sys.{'meta_path' if value is sys.meta_path else 'path_hooks'}")
                if value is gc.callbacks and not opens_gc:
                    _refuse("Forbidden access to gc.callbacks")
                return value
            if kind is dict:
                if value is sys.modules or value is sys.path_importer_cache:
                    return types.MappingProxyType(value)
                if "__builtins__" in value or "__build_class__" in value:
                    _refuse("Forbidden access to module namespace")
                if "__spec__" in value:
                    under_policy(_gates.check_safer_result, value, imports)
                return value
            if kind is function_type and is_script_function(value):
                return value
            if kind is builtin_method and (type(value.__self__), value.__name__) in methods:
                return value
            verdict = entered.get(id(value))
            if verdict is not None and verdict[0] is value:
                return verdict[1]
            if entered_live.get(id(value)) is value:
                return value
            if kind is _gates._DelegatingSafeModule:
                # ``_gates.evaluate_import`` returns ``_gates``'s wrappers of ``operator`` and ``string``; hand out
                # this engine's.
                return replacements[id(_gates._REAL_MODULES[id(value)])][1]
            if isinstance(value, (types.FrameType, types.CodeType)):
                _refuse(f"Forbidden access to {kind.__name__} object")
            if isinstance(value, engine_types) or any(value is engine for engine in engine_types):
                _refuse("Forbidden access to the script engine")
            if isinstance(value, functools.partial):
                # Not remembered: a script can change ``keywords`` later.
                func, args, keywords = check(value.func), check_all(value.args), check_values(dict(value.keywords))
                if func is value.func and args is value.args and all(keywords[name] is value.keywords[name] for name in keywords):
                    return value
                return functools.partial(func, *args, **keywords)
            if calls_script(value):
                # Not ``remember_callable``: it reads the instance's ``__name__`` too.
                with contextlib.suppress(TypeError):  # its type has no weak references
                    entered_live[id(value)] = value
                return value
            under_policy(_gates.check_safer_result, value, imports)
            if isinstance(value, types.ModuleType):
                remember(entered, value, value)
                return value
            if callable(value):
                result = adapt(value)
                if kind is not builtin_method and kind is not method_type:
                    remember_callable(entered, entered_live, value, result)
                return result
            if hashes_normally(kind) and not isinstance(value, (dict, importlib.machinery.ModuleSpec, importlib.abc.Loader)):
                if len(safe_types) >= _MAX_VERDICTS:
                    safe_types.clear()
                    safe_types.update(_SAFE_TYPES)
                if not _is_module_level(kind):
                    run.note_verdict(functools.partial(safe_types.discard, kind))
                safe_types.add(kind)
            return value

        def adapt(func: Any) -> Any:
            """*func*, or what the script gets instead of it. The policy has already allowed *func*."""
            if adapted.get(id(func)) is func:
                return func
            result = safe_version(func)
            if result is not func:
                adapted[id(result)] = result
            return result

        def by_name(func: Callable[..., Any], parameter: str) -> Callable[..., Any]:
            """*func*, which finds an object by name, held to what the script may import and hold.

            The result is checked here because C code (``map``) can pass it on without the script seeing it.
            ``mock.patch.dict`` is a class, and a script gets a function for it too.
            """

            @functools.wraps(func)
            def find(*args: Any, **kwargs: Any) -> Any:
                under_policy(_gates.check_named_module, func, parameter, args, kwargs, imports)
                return check(func(*args, **kwargs))

            # ``inspect.unwrap`` reads this and would give C code the unchecked function.
            del find.__wrapped__
            return find

        def step(func: Any) -> Any:
            """*func* for C code that calls it with the items of an iterable: it takes and gives only what a script may hold."""
            func = callee(func)
            if id(func) in _PLAIN_FUNCTION_IDS or (type(func) is function_type and is_script_function(func)):
                return func  # a script's function checks its own parameters
            if isinstance(func, functools.partial):
                return lambda *args: check(callee(func)(*check_all(args)))
            return lambda *args: check(func(*check_all(args)))

        class Map(builtins.map):  # pyright: ignore[reportMissingTypeArgument]
            def __new__(cls, func: Any, /, *iterables: Any, **options: Any) -> Any:
                return super().__new__(cls, step(func), *iterables, **options)

        class Starmap(itertools.starmap):  # pyright: ignore[reportMissingTypeArgument]
            def __new__(cls, func: Any, iterable: Any, /) -> Any:
                return super().__new__(cls, step(func), iterable)

        class Accumulate(itertools.accumulate):  # pyright: ignore[reportMissingTypeArgument]
            def __new__(cls, iterable: Any, func: Any = None, *, initial: Any = None) -> Any:
                return super().__new__(cls, iterable, None if func is None else step(func), initial=initial)

        def reduce(func: Any, iterable: Any, /, *initial: Any, **options: Any) -> Any:
            return functools.reduce(step(func), iterable, *initial, **options)

        for replaced, stand_in in ((builtins.map, Map), (itertools.starmap, Starmap), (itertools.accumulate, Accumulate), (functools.reduce, reduce)):
            stand_in.__name__ = stand_in.__qualname__ = replaced.__name__
            stand_in.__module__ = replaced.__module__

        def safe_version(func: Any) -> Any:
            owner = getattr(func, "__self__", None)
            name = getattr(func, "__name__", "")
            if name in _FORMAT_NAMES and isinstance(owner, str):
                return functools.partial(format_text, owner) if name == "format" else functools.partial(format_map_text, owner)
            if name in _ALARM_FUNCTIONS and getattr(func, "__module__", "") in ("signal", "_signal"):
                _refuse(f"Forbidden access to function: {name}")
            parameter = _gates.by_name_parameter(func)
            if parameter is not None:
                return by_name(func, parameter)
            return _from_this_frame(func) if _needs_normal_builtins(func) else _gates._maybe_wrap_callable(func)

        def callee(func: Any) -> Any:
            """What to call for a call of *func*."""
            kind: Any = type(func)
            if kind is builtin_method:
                if (type(func.__self__), func.__name__) in methods:
                    return func
            elif kind is function_type:
                if is_script_function(func):
                    return func
            elif kind is method_type:
                inner = func.__func__
                if type(inner) is function_type and is_script_function(inner):
                    return func
                verdict = called.get(id(inner))
                if verdict is not None and verdict[0] is inner and verdict[1] is inner:
                    return func
            verdict = called.get(id(func))
            if verdict is not None and verdict[0] is func:
                return verdict[1]
            if called_live.get(id(func)) is func:
                return func
            return callee_new(func)

        def callee_new(func: Any) -> Any:
            if not callable(func):
                return func  # the call itself raises CPython's TypeError
            if id(func) in unchecked_tools:
                # A direct call checks the result itself, so it takes the tool without its wrapper.
                tool = callee(unchecked_tools[id(func)])
                remember(called, func, tool)
                return tool
            if calls_script(func):
                result = check(func)
                # ``check`` does not remember a ``functools.partial``, whose ``keywords`` can change.
                if entered_live.get(id(func)) is func:
                    called_live[id(func)] = func
                return result
            kind: Any = type(func)
            name = getattr(func, "__name__", None)
            if (
                kind is builtin_method
                and func.__module__ == "builtins"
                and not any(func is tool for tool in static_tools.values())
            ):
                _refuse(f"Invoking a builtin function that has not been explicitly added as a tool is not allowed ({name}).")
            if (
                isinstance(name, str)
                and name.startswith("__")
                and name.endswith("__")
                and name not in static_tools
                and name not in _gates.ALLOWED_DUNDER_METHODS
            ):
                _refuse(f"Forbidden call to dunder function: {name}")
            result = check(func)
            if isinstance(func, functools.partial):
                return result
            owner: Any = getattr(func, "__self__", None)
            if kind is builtin_method and not isinstance(owner, types.ModuleType):
                # A bound method is a new object on every read, so the verdict is kept for its owner's type.
                if result is func and owner is not None and not isinstance(owner, type) and hashes_normally(type(owner)):
                    if len(methods) >= _MAX_VERDICTS:
                        for known in (methods, fixed_methods):
                            known.clear()
                            known.update(_PLAIN_METHODS)
                    owner_kind = type(owner)
                    if not _is_module_level(owner_kind):
                        run.note_verdict(functools.partial(methods.discard, (owner_kind, name)))
                    methods.add((owner_kind, name))
            elif kind is method_type:
                if result is func:
                    inner: Any = getattr(func, "__func__")  # noqa: B009 - the checkers take func for a plain function here
                    if type(inner) is function_type:
                        remember(called, inner, inner)
            else:
                remember_callable(called, called_live, func, result)
            return result

        def method(owner: Any, name: str) -> Any:
            """``callee(owner.name)``."""
            func = getattr(owner, name)
            kind: Any = type(owner)
            if (kind, name) in fixed_methods:
                return func
            if type(func) is not builtin_method:
                return callee(func)
            verdict = called.get(id(func))
            if verdict is not None and verdict[0] is func:
                return verdict[1]
            result = callee(func)
            if kind is types.ModuleType:
                # The module holds this object, as ``random`` holds a method of its shared generator.
                remember(called, func, result)
            elif (
                func.__name__ == name
                and (kind, name) in methods
                and kind.__dictoffset__ == 0
                and kind.__getattribute__ is object.__getattribute__
                and _is_module_level(kind)
                and type(getattr(kind, name, None)) is types.MethodDescriptorType
            ):
                fixed_methods.add((kind, name))
            return result

        def attribute(owner: Any, name: str) -> Any:
            value = getattr(owner, name)
            return value if type(value) in safe_types else check_new(value)

        def named_attribute(owner: Any, name: Any, *default: Any) -> Any:
            """``getattr`` for a name that is only known at run time."""
            if isinstance(name, str) and _gates.is_forbidden_dunder_attribute(name):
                _refuse(f"Forbidden access to dunder attribute: {name}")
            return check(getattr(owner, name, *default))

        def attrgetter(*names: Any) -> Any:
            if not names or not all(isinstance(name, str) for name in names):
                return operator.attrgetter(*names)  # CPython's TypeError

            def read(owner: Any, dotted: str) -> Any:
                for name in dotted.split("."):
                    owner = named_attribute(owner, name)
                return owner

            if len(names) == 1:
                return lambda owner: read(owner, names[0])
            return lambda owner: tuple(read(owner, name) for name in names)

        def methodcaller(name: Any, *args: Any, **kwargs: Any) -> Any:
            if not isinstance(name, str):
                raise TypeError("method name must be a string")
            return lambda owner: check(callee(named_attribute(owner, name))(*args, **kwargs))

        def call(func: Any, /, *args: Any, **kwargs: Any) -> Any:
            return check(callee(func)(*args, **kwargs))

        for tool in (attrgetter, methodcaller, call):
            tool.__qualname__ = tool.__name__  # CPython's TypeError for wrong arguments shows it

        class Formatter(string.Formatter):
            def get_field(self, field_name: str, args: Any, kwargs: Any) -> Any:
                first, rest = _gates._string.formatter_field_name_split(field_name)
                steps = list(rest)
                for is_attribute, key in steps:
                    if is_attribute and _gates.is_forbidden_dunder_attribute(str(key)):
                        _refuse(f"Forbidden access to dunder attribute: {key}")
                value = check(self.get_value(first, args, kwargs))
                for is_attribute, key in steps:
                    value = named_attribute(value, key) if is_attribute else check(value[key])
                return value, first

        class TextFormatter(Formatter):
            """``str.format``, which also numbers ``{.name}`` and ``{[0]}``. Before Python 3.14 ``string.Formatter`` numbers only ``{}``.

            One object formats one text. ``'{} {0}'`` works here, where CPython refuses to mix the two kinds.
            """

            def __init__(self) -> None:
                self._numbers: Iterator[int] = itertools.count()

            def parse(self, format_string: Any) -> Iterator[tuple[Any, ...]]:
                # A nested format spec is parsed while its field waits here, so the numbers come in CPython's order.
                for literal, field, spec, conversion in super().parse(format_string):
                    if field is not None and field[:1] in ("", ".", "["):
                        field = f"{next(self._numbers)}{field}"
                    yield literal, field, spec, conversion

        def format_text(template: str, /, *args: Any, **kwargs: Any) -> str:
            return TextFormatter().vformat(template, args, kwargs)

        def format_map_text(template: str, mapping: Any, /) -> str:
            return TextFormatter().vformat(template, (), mapping)

        def update_wrapper(
            wrapper: Any,
            wrapped: Any,
            assigned: Any = functools.WRAPPER_ASSIGNMENTS,
            updated: Any = functools.WRAPPER_UPDATES,
        ) -> Any:
            if type(wrapper) is not function_type or not is_script_function(wrapper):
                _refuse(f"Forbidden target for functools.update_wrapper: {type(wrapper).__name__}")
            assigned_names = tuple(assigned)
            for name in assigned_names:
                if type(name) is not str or (name not in _WRAPPER_ASSIGNMENTS and _gates.is_forbidden_dunder_attribute(name)):
                    _refuse(f"Forbidden attribute in functools.update_wrapper: {name!r}")
            updated_names = tuple(updated)
            for name in updated_names:
                if type(name) is not str or (name != "__dict__" and _gates.is_forbidden_dunder_attribute(name)):
                    _refuse(f"Forbidden attribute in functools.update_wrapper: {name!r}")
            for name in assigned_names:
                try:
                    value = getattr(wrapped, name) if name in _WRAPPER_ASSIGNMENTS else named_attribute(wrapped, name)
                except AttributeError:
                    continue
                setattr(wrapper, name, check(value))
            for name in updated_names:
                target_dict = getattr(wrapper, name)
                source_dict = getattr(wrapped, name, {})
                if not isinstance(source_dict, Mapping):
                    _refuse(f"Forbidden mapping in functools.update_wrapper: {type(source_dict).__name__}")
                copied: dict[Any, Any] = {}
                for key, value in dict(source_dict).items():
                    if isinstance(key, str):
                        raw_key = str.__str__(key)
                        if name == "__dict__" and raw_key == "__wrapped__":
                            continue
                        if raw_key not in _WRAPPER_ASSIGNMENTS and _gates.is_forbidden_dunder_attribute(raw_key):
                            _refuse(f"Forbidden access to dunder attribute: {raw_key}")
                    copied[check(key)] = check(value)
                target_dict.update(copied)
            setattr(wrapper, "__wrapped__", check(wrapped))
            return wrapper

        def wraps(
            wrapped: Any,
            assigned: Any = functools.WRAPPER_ASSIGNMENTS,
            updated: Any = functools.WRAPPER_UPDATES,
        ) -> Any:
            return functools.partial(update_wrapper, wrapped=wrapped, assigned=assigned, updated=updated)

        for replaced, stand_in in ((functools.update_wrapper, update_wrapper), (functools.wraps, wraps)):
            stand_in.__name__ = stand_in.__qualname__ = replaced.__name__
            stand_in.__module__ = replaced.__module__

        def safe_module(real: types.ModuleType, **safe: Any) -> types.ModuleType:
            proxy = _gates._DelegatingSafeModule(real, imports)
            for name, value in safe.items():
                setattr(proxy, name, value)
            return proxy

        # Python 3.10 has no operator.call.
        operator_call = {"call": call} if hasattr(operator, "call") else {}
        # Objects that reach attributes by name in C code, and what a script gets for each.
        safe_versions: list[tuple[Any, Any]] = [
            (operator.attrgetter, attrgetter),
            (operator.methodcaller, methodcaller),
            (string.Formatter, Formatter),
            (str.format, format_text),
            (str.format_map, format_map_text),
            (operator, safe_module(operator, attrgetter=attrgetter, methodcaller=methodcaller, **operator_call)),
            (string, safe_module(string, Formatter=Formatter)),
            (getattr, named_attribute),
            (_gates.nodunder_getattr, named_attribute),
            (builtins.map, Map),
            (itertools.starmap, Starmap),
            (itertools.accumulate, Accumulate),
            (functools.reduce, reduce),
            (functools.update_wrapper, update_wrapper),
            (functools.wraps, wraps),
            # ``_gates``'s own versions check names, but not what is called.
            (_gates._safe_methodcaller, methodcaller),
            (_gates._SafeFormatter, Formatter),
            *((getattr(operator, name), safe) for name, safe in operator_call.items()),
        ]
        replacements: dict[int, tuple[Any, Any]] = {id(real): (real, safe) for real, safe in safe_versions}
        entered.update(replacements)
        called.update(replacements)

        def check_all(values: Any) -> Any:
            """*values*, a tuple or a list, with each item checked; a copy where an item had to change."""
            for value in values:
                if type(value) not in safe_types:
                    break
            else:
                return values
            changed: list[Any] | None = None
            for index, value in enumerate(values):
                if type(value) not in safe_types:
                    checked = check_new(value)
                    if checked is not value:
                        changed = changed or list(values)
                        changed[index] = checked
            return values if changed is None else type(values)(changed)

        def check_values(mapping: dict[str, Any]) -> dict[str, Any]:
            """*mapping* with each value checked; a copy where a value had to change."""
            values = list(mapping.values())
            checked = check_all(values)
            return mapping if checked is values else dict(zip(mapping, checked))

        def check_mapping(mapping: Any) -> Any:
            """What ``**mapping`` passes on. ``dict(**mapping)`` refuses repeated keys as a call does. Without ``keys`` the call itself raises CPython's TypeError."""
            return check_values(dict(**mapping)) if hasattr(mapping, "keys") else mapping

        def enter(*params: Any, **named: Any) -> None:
            """Prologue of a lambda. A lambda cannot rebind a parameter, so a value that needs a safe version is refused."""
            if run.expired():
                stop()
            values = tuple(named.values())
            if check_all(params) is not params or (values and check_all(values) is not values):
                _refuse("Forbidden lambda argument: library code passed an unchecked function or module. Use def instead of lambda")

        def unpack(value: Any, shape: tuple[Any, ...]) -> Any:
            if type(value) in (tuple, list) and not any(shape):
                return check_all(value)
            starred = shape[0] is Ellipsis
            if type(value) in (tuple, list):
                parts = value
            elif not hasattr(value, "__iter__") and not hasattr(value, "__getitem__"):
                return value  # the assignment itself raises CPython's TypeError
            else:
                # One item more than there are targets is enough for CPython to raise "too many values".
                parts = tuple(value if starred else itertools.islice(value, len(shape) + 1))
            parts = check_all(parts)
            out: list[Any] | None = None
            if starred:
                before, middle, after = shape[1:]
                end = len(parts) - len(after)
                if end < len(before):
                    return parts
                if middle:
                    slice_parts = parts[len(before):end]
                    updated = unpack(slice_parts, middle)
                    if updated is not slice_parts:
                        out = list(parts)
                        out[len(before):end] = updated
                indexed: Iterable[tuple[int, Any]] = [
                    *enumerate(before),
                    *((end + offset, inner) for offset, inner in enumerate(after)),
                ]
            else:
                if len(parts) != len(shape):
                    return parts
                indexed = enumerate(shape)
            for index, inner in indexed:
                if inner:
                    updated = unpack(parts[index], inner)
                    if updated is not parts[index]:
                        out = out or list(parts)
                        out[index] = updated
            return parts if out is None else type(parts)(out)

        def unpack_each(value: Any, shapes: tuple[tuple[Any, ...], ...]) -> tuple[Any, ...]:
            return tuple(unpack(value, shape) if shape else value for shape in shapes)

        def items(iterable: Any, shape: tuple[Any, ...]) -> Iterable[Any]:
            if not shape and type(iterable) in (range, str, bytes):
                return iterable
            # ``islice`` calls ``iter`` here, so an object that is not iterable fails now and not at the first item.
            # ``iter`` itself can return an iterator without ``__iter__``, which the loops below could not take.
            iterator = itertools.islice(iterable, None)
            return unpacked_items(iterator, shape) if shape else checked_items(iterator)

        def checked_items(iterable: Iterable[Any]) -> Iterator[Any]:
            for item in iterable:
                yield item if type(item) in safe_types else check_new(item)

        def unpacked_items(iterable: Iterable[Any], shape: tuple[Any, ...]) -> Iterator[Any]:
            flat = not any(shape)
            for item in iterable:
                if flat and type(item) is tuple:
                    for part in item:
                        if type(part) not in safe_types:
                            item = unpack(item, shape)
                            break
                    yield item
                else:
                    yield unpack(item, shape)

        def managed(manager: Any, shape: tuple[Any, ...]) -> _Managed:
            # ``with`` looks for both methods on the type, not on its metaclass, before it runs anything.
            # CPython 3.14 checks ``__exit__`` first and appends ``(missed <name> method)``.
            for name in ("__exit__", "__enter__"):
                if not any(name in vars(base) for base in type(manager).__mro__):
                    detail = f" (missed {name} method)" if sys.version_info >= (3, 14) else ""
                    raise TypeError(f"'{type(manager).__name__}' object does not support the context manager protocol{detail}")
            return _Managed(manager, (lambda value: unpack(check(value), shape)) if shape else check)

        def catchable(kind: Any) -> Any:
            """The exception types of an ``except`` clause, without the ones that end a script."""
            if isinstance(kind, tuple):
                return tuple(catchable(item) for item in kind)
            if kind is BaseException:
                return Exception
            if isinstance(kind, type) and issubclass(kind, BaseException) and not issubclass(kind, Exception):
                return ()
            return kind

        def writable(owner: Any) -> Any:
            if isinstance(owner, (types.ModuleType, type)):
                _gates._reject_shared_object_mutation(owner)
            return owner

        def deletable(owner: Any) -> Any:
            if isinstance(owner, (types.ModuleType, type)):
                _gates._reject_shared_object_deletion(owner)
            return owner

        def run_import(node: ast.Import | ast.ImportFrom) -> dict[str, Any]:
            names: dict[str, Any] = {}
            under_policy(_gates.evaluate_import, node, names, imports, static_tools)
            return names

        def import_(name: str, asname: str | None, target: str) -> Any:
            return check(run_import(ast.Import([ast.alias(name, asname)]))[target])

        def import_from(module: str, name: str, target: str) -> Any:
            value = run_import(ast.ImportFrom(module, [ast.alias(name, target)], 0))[target]
            if module in ("operator", "string"):
                # Read the name from this engine's version of the module.
                return named_attribute(import_(module, None, module), name)
            return check(value)

        def import_star(module: str) -> None:
            names = run_import(ast.ImportFrom(module, [ast.alias("*", None)], 0))
            if module in ("operator", "string"):
                proxy = import_(module, None, module)
                for name in names:
                    if name not in _UNBINDABLE_NAMES:
                        run.state[name] = named_attribute(proxy, name)
                return
            for name, value in names.items():
                if name in _UNBINDABLE_NAMES:
                    continue
                run.state[name] = check(value)

        def last(value: Any) -> Any:
            if value is not None:
                run.value = value
            return value

        def mark_result() -> None:
            if sys._getframe(1).f_globals is run.state:
                run.result_stored = True

        def check_item(owner: Any) -> Any:
            return _KeptItem(owner, check)

        def check_attribute(owner: Any) -> Any:
            return _KeptAttribute(writable(owner), check)

        def keep_item(owner: Any) -> Any:
            return _KeptItem(owner, check, last)

        def keep_attribute(owner: Any) -> Any:
            return _KeptAttribute(writable(owner), check, last)

        def undefined(name: str) -> NoReturn:
            raise NameError(f"name '{name}' is not defined", name=name)

        def stop() -> NoReturn:
            handled = sys.exc_info()[1]
            # Not isinstance: for another type it reads ``handled.__class__``, and a ``__getattribute__`` of the script
            # would run into this deadline check again, without end.
            if handled is not None and issubclass(type(handled), ExecutionTimeoutError):
                # A ``finally`` runs. A new error here would chain to this one, and CPython walks the whole chain on every raise.
                raise handled
            raise ExecutionTimeoutError(run.limit_message)

        return {
            "any_error": Exception,
            "attribute": attribute,
            "callee": callee,
            "catchable": catchable,
            "check": check,
            "check_all": check_all,
            "check_attribute": check_attribute,
            "check_item": check_item,
            "check_mapping": check_mapping,
            "check_values": check_values,
            "deletable": deletable,
            "enter": enter,
            "expired": run.expired,
            "import_": import_,
            "import_from": import_from,
            "import_star": import_star,
            "items": items,
            "keep_attribute": keep_attribute,
            "keep_item": keep_item,
            "last": last,
            "managed": managed,
            "map": Map,
            "mark_result": mark_result,
            "method": method,
            "safe_types": safe_types,
            "stop": stop,
            "type": type,
            "undefined": undefined,
            "unpack": unpack,
            "unpack_each": unpack_each,
            "writable": writable,
        }
