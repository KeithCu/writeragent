"""smolagents-compatible ``CompiledPythonExecutor`` adapter over the public ``Executor``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NoReturn, final

from . import _gates
from .executor import Executor
from .policy import Allow, Policy

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


@final
class _FinalAnswer(BaseException):
    """Ends the script at its ``final_answer`` call. Not an ``Exception``, so the script cannot catch it."""

    def __init__(self, value: Any) -> None:
        super().__init__()
        self.value = value


class CompiledPythonExecutor:
    """Drop-in ``LocalPythonExecutor`` replacement for smolagents ``CodeAgent``.

    Uses an allowlist policy (``BASE_BUILTIN_MODULES`` plus *additional_authorized_imports*),
    intercepts ``final_answer`` as a terminal step, and exposes captured stdout on
    ``state["_print_outputs"]``.

    The adapter keeps ``files=False``, ``network=False`` and ``process=False``. The import rule
    never opens native code, subinterpreters, ``os`` or file-module functions. Naming a process
    or network module, or ``"*"``, in *additional_authorized_imports* opens its functions by
    design (``Policy.relaxed_roots``), even though the adapter keeps ``process=False`` and
    ``network=False``; ``"os"`` gives a filtered ``os`` proxy (without ``os.getpid``,
    ``os.system``, etc.). For file functions, use ``Executor(policy=Policy(files=True, ...))``. For the real ``os``
    module, use ``Policy(imports=Allow("os"), process=True)``, which also allows ``subprocess``,
    ``multiprocessing`` and ``pty``. For a single operation, pass a host Python function that
    wraps it in *additional_functions* (e.g. ``def pid(): return os.getpid()``); passing
    ``os.getpid`` itself is refused. No policy opens native code or subinterpreters.
    """

    _executor: Executor
    state: dict[Any, Any]
    additional_authorized_imports: list[str]
    additional_functions: dict[str, Callable[..., Any]]
    static_tools: dict[str, Any]

    def __init__(
        self,
        additional_authorized_imports: list[str],
        max_print_outputs_length: int | None = None,
        additional_functions: dict[str, Callable[..., Any]] | None = None,
        timeout_seconds: float | None = _gates.MAX_EXECUTION_TIME_SECONDS,
        *,
        require_audit: bool = False,
    ) -> None:
        max_stdout = _gates.DEFAULT_MAX_LEN_OUTPUT if max_print_outputs_length is None else max_print_outputs_length
        self._executor = Executor(
            policy=Policy(imports=Allow(*additional_authorized_imports)),
            timeout=timeout_seconds,
            max_stdout=max_stdout,
            require_audit=require_audit,
        )
        self.state = self._executor.state
        self.additional_authorized_imports = list(additional_authorized_imports)
        self.additional_functions = dict(additional_functions) if additional_functions is not None else {}
        self.static_tools = {}
        self.send_tools({})

    def send_variables(self, variables: Mapping[str, Any]) -> None:
        self.state.update(variables)

    def send_tools(self, tools: Mapping[str, Any]) -> None:
        self.static_tools = {**tools, **_gates.BASE_PYTHON_TOOLS, **self.additional_functions}
        functions = dict(self.static_tools)
        if "final_answer" in functions:
            answer = functions["final_answer"]

            def final_answer(*args: Any, **kwargs: Any) -> NoReturn:
                raise _FinalAnswer(answer(*args, **kwargs))

            functions["final_answer"] = final_answer
        self._executor.functions = functions

    def __call__(self, code_action: str) -> _gates.CodeOutput:
        is_final_answer = False
        try:
            try:
                output = self._executor.run(code_action).value
            except _FinalAnswer as final:
                output = final.value
                is_final_answer = True
        finally:
            self.state["_print_outputs"] = self._executor.stdout
        return _gates.CodeOutput(output=output, logs=self._executor.stdout, is_final_answer=is_final_answer)
