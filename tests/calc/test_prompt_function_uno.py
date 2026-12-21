# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from __future__ import annotations

import math
import struct

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import libreoffice_version, with_native_doc


@native_test
def test_prompt_addin_metadata(ctx):
    from plugin.calc.prompt_addin import PromptFunction

    func = PromptFunction(ctx)
    assert func.getProgrammaticFunctionName("PROMPT") == "prompt"
    assert func.getDisplayFunctionName("prompt") == "PROMPT"
    assert func.getProgrammaticFunctionName("PYTHON") == ""


@native_test
@with_native_doc("calc")
def test_python_addin_execution(ctx, doc):
    from plugin.calc.python.addin import PythonFunction
    from plugin.framework.config import save
    import unittest.mock

    save({"scripting.python_session_mode": "isolated"})

    func = PythonFunction(ctx)

    with unittest.mock.patch("plugin.calc.python.function.run_code_in_user_venv") as mock_run:
        mock_run.reset_mock()
        mock_run.return_value = {"status": "ok", "result": 42}
        res = func.py(doc, "result = 21 * 2")
        assert res == 42.0
        mock_run.assert_called_with(
            "result = 21 * 2",
            data=None,
            bindings={"scoped_dir": None},
            session_id=None,
            python_tool_domain="",
            one_figure=True,
            calc_settings=unittest.mock.ANY,
        )

        mock_run.reset_mock()
        mock_run.return_value = {"status": "ok", "result": 42}
        res = func.python(doc, "result = 21 * 2")
        assert res == 42.0
        mock_run.assert_called_with(
            "result = 21 * 2",
            data=None,
            bindings={"scoped_dir": None},
            session_id=None,
            python_tool_domain="",
            one_figure=True,
            calc_settings=unittest.mock.ANY,
        )

        mock_run.reset_mock()
        mock_run.return_value = {"status": "ok", "result": 6}
        res = func.python(doc, "result = float(np.sum(data))", (((1.0,), (2.0,), (3.0,)),))
        assert res == 6.0
        mock_run.assert_called_once()
        call_kw = mock_run.call_args
        assert call_kw[0][0] == "result = float(np.sum(data))"
        from plugin.scripting.payload_codec import is_calc_range_payload

        wire = call_kw[1]["data"]
        assert is_calc_range_payload(wire)
        assert wire["shape"] == [3, 1]
        assert wire["data"] == [[1.0], [2.0], [3.0]]

        mock_run.reset_mock()
        mock_run.return_value = {"status": "ok", "result": 9.0}
        col_a = ((1.0,), (2.0,), (3.0,))
        col_b = ((4.0,), (5.0,))
        res = func.python(doc, "result = float(np.sum(data[0])) + float(np.sum(data[1]))", (col_a, col_b))
        assert res == 9.0
        wire = mock_run.call_args.kwargs["data"]
        from plugin.scripting.payload_codec import is_multi_data

        assert is_multi_data(wire)

        mock_run.reset_mock()
        mock_run.return_value = {"status": "ok", "result": 7919}
        res = func.python(doc, "result = sp.prime(int(data.values[0][0]))", 1000.0)
        assert res == 7919.0
        mock_run.assert_called_once()
        call_kw = mock_run.call_args
        assert call_kw[0][0] == "result = sp.prime(int(data.values[0][0]))"
        wire = call_kw[1]["data"]
        assert is_calc_range_payload(wire)
        assert wire["shape"] == [1, 1]
        assert wire["data"] == [[1000.0]]

        # Generic worker failures (no timeout / venv / USER_STOPPED hint) are #VALUE! (519).
        mock_run.return_value = {"status": "error", "message": "Syntax error"}
        res = func.python(doc, "bad code")
        assert isinstance(res, float)
        assert not math.isfinite(res)
        raw = struct.unpack("Q", struct.pack("d", res))[0]
        assert raw == 0x7FF8000000000000 | 519

        is_268 = libreoffice_version(ctx) >= (26, 8)

        def assert_list_result(res, rows):
            if is_268:
                assert (res.type.typeName, res.value) == ("[][]any", rows)
            else:
                assert res == rows[0][0]

        mock_run.reset_mock()
        mock_run.return_value = {"status": "ok", "result": [2, 3, 5]}
        res = func.python(doc, "some code 1d")
        assert_list_result(res, ((2.0,), (3.0,), (5.0,)))

        mock_run.reset_mock()
        mock_run.return_value = {"status": "ok", "result": [[2, 3], [5, 7]]}
        res = func.python(doc, "some code 2d")
        assert_list_result(res, ((2.0, 3.0), (5.0, 7.0)))

        mock_run.reset_mock()
        mock_run.return_value = {"status": "ok", "result": [7919, 7927, 7933, 7937, 7949, 7951]}
        res = func.python(doc, "[sp.prime(x) for x in range(1000, 1006)]")
        assert_list_result(res, ((7919.0,), (7927.0,), (7933.0,), (7937.0,), (7949.0,), (7951.0,)))
        mock_run.assert_called_with(
            "[sp.prime(x) for x in range(1000, 1006)]",
            data=None,
            bindings={"scoped_dir": None},
            session_id=None,
            python_tool_domain="",
            one_figure=True,
            calc_settings=unittest.mock.ANY,
        )
