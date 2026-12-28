# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Tests for consolidated plugin.framework.tool."""

import pytest
import threading
import time
import types
from typing import Any
from unittest.mock import MagicMock, patch

from tests.harness.strip_bundle import skip_if_release_build

from plugin.framework.queue_executor import main
from plugin.framework.tool import SelectionPin, ToolBase, ToolContext, ToolRegistry, ToolBaseDummy
from plugin.framework.service import ServiceRegistry
from plugin.tests.testing_utils import DisposedException, TestingFactory

# ── Tool Context Tests ───────────────────────────────────────────────

def test_tool_context_derive():
    sentinels = {
        "doc": object(),
        "ctx": object(),
        "doc_type": "writer",
        "services": object(),
        "caller": "caller_sentinel",
        "active_page_index": 42,
        "status_callback": lambda s: None,
        "append_thinking_callback": lambda s: None,
        "approval_callback": lambda s: True,
        "chat_append_callback": lambda s: None,
        "active_domain": "active_domain_sentinel",
        "python_tool_domain": "python_domain_sentinel",
        "read_only_target": False,
        "send_cancellation": object(),
        "uno_services_supported": frozenset({"com.sun.star.text.CustomService"}),
        "selection_pin": SelectionPin(object(), object()),
    }
    parent = ToolContext(**sentinels)
    other = object()
    child = parent.derive(doc=other, doc_type="calc", read_only_target=True)

    assert child.doc is other
    assert child.doc_type == "calc"
    assert child.read_only_target is True

    assert child.ctx is sentinels["ctx"]
    assert child.services is sentinels["services"]
    assert child.caller == sentinels["caller"]
    assert child.active_page_index == sentinels["active_page_index"]
    assert child.status_callback is sentinels["status_callback"]
    assert child.append_thinking_callback is sentinels["append_thinking_callback"]
    assert child.approval_callback is sentinels["approval_callback"]
    assert child.chat_append_callback is sentinels["chat_append_callback"]
    assert child.active_domain == sentinels["active_domain"]
    assert child.python_tool_domain == sentinels["python_tool_domain"]
    assert child.send_cancellation is sentinels["send_cancellation"]
    assert child.uno_services_supported == frozenset({"com.sun.star.sheet.SpreadsheetDocument"})
    assert child.selection_pin is sentinels["selection_pin"]

    # Keeping doc_type unchanged preserves the parent's uno_services_supported;
    # overriding both doc_type and uno_services_supported uses the explicit set.
    same_type_child = parent.derive(doc=other)
    assert same_type_child.uno_services_supported is sentinels["uno_services_supported"]

    custom_services = frozenset({"com.sun.star.drawing.DrawingDocument"})
    explicit_child = parent.derive(doc_type="calc", uno_services_supported=custom_services)
    assert explicit_child.uno_services_supported is custom_services

    doc_a = object()
    pin = SelectionPin(object(), doc_a)
    assert pin.applies_to(doc_a) is True
    assert pin.applies_to(object()) is False
    assert pin.applies_to(None) is False

def test_selection_pin_applies_to_second_wrapper_of_same_document():
    """PyUNO can hand out a second wrapper for one document; the pin still applies to it."""

    class _DocWrapper:
        def __init__(self, key: str) -> None:
            self.key = key

        def __eq__(self, other: object) -> bool:
            return isinstance(other, _DocWrapper) and self.key == other.key

    doc_a = _DocWrapper("a")
    doc_a_wrapper = _DocWrapper("a")
    assert doc_a is not doc_a_wrapper
    pin = SelectionPin(object(), doc_a)
    assert pin.applies_to(doc_a_wrapper) is True
    assert pin.applies_to(object()) is False


# ── Tool Base Tests ──────────────────────────────────────────────────

class ValidTool(ToolBase):
    name = "edit_doc"
    description = "edit doc"
    parameters = {
        "properties": {
            "text": {"type": "string"}
        },
        "required": ["text"]
    }
    def execute(self, ctx, **kwargs):
        return {"status": "ok"}

class ReadTool(ToolBase):
    name = "get_info"
    def execute(self, ctx, **kwargs): pass

class ExplictMutateTool(ToolBase):
    name = "get_but_mutates"
    is_mutation = True
    def execute(self, ctx, **kwargs): pass

def _make_detects_mutation_cases() -> list[Any]:
    class UnnamedTool(ToolBase):
        name = None
        def execute(self, ctx, **kwargs): pass

    class DomainListTool(ToolBase):
        name = "image_list"
        def execute(self, ctx, **kwargs): pass

    class DomainGetInfoTool(ToolBase):
        name = "style_get_info"
        def execute(self, ctx, **kwargs): pass

    class DomainMutateTool(ToolBase):
        name = "image_insert"
        def execute(self, ctx, **kwargs): pass

    from plugin.writer.specialized_base import SpecializedWorkflowFinished
    from plugin.calc.search import ReplaceInSpreadsheet
    from plugin.calc.errors import DetectErrors
    from plugin.calc.sheet_filter import GetSheetFilter
    from plugin.chatbot.web_research import WebResearchTool
    from plugin.writer.images.images import ImageDownload
    from plugin.writer.search import SearchInDocument

    return [
        pytest.param(ValidTool, True, id="non_get_prefix"),
        pytest.param(ReadTool, False, id="get_prefix"),
        pytest.param(ExplictMutateTool, True, id="explicit_is_mutation"),
        pytest.param(UnnamedTool, True, id="unnamed"),
        pytest.param(DomainListTool, False, id="domain_list"),
        pytest.param(DomainGetInfoTool, False, id="domain_get_info"),
        pytest.param(DomainMutateTool, True, id="domain_insert"),
        pytest.param(SpecializedWorkflowFinished, False, id="specialized_finished"),
        pytest.param(ReplaceInSpreadsheet, True, id="replace_in_spreadsheet"),
        pytest.param(DetectErrors, False, id="detect_errors"),
        pytest.param(GetSheetFilter, False, id="get_sheet_filter"),
        # WEB-RESEARCH-CARET: name lacks a read verb, so is_mutation=False is required.
        pytest.param(WebResearchTool, False, id="web_research"),
        # The bare name "search" fits no read-verb rule, so is_mutation=False is required.
        pytest.param(SearchInDocument, False, id="search"),
        pytest.param(ImageDownload, False, id="image_download"),
    ]


@pytest.mark.parametrize(("tool_cls", "expected"), _make_detects_mutation_cases())
def test_detects_mutation(tool_cls: type[ToolBase], expected: bool) -> None:
    assert tool_cls().detects_mutation() is expected

def test_requires_document_lock_default_matches_detects_mutation():
    tool1 = ValidTool()
    assert tool1.requires_document_lock() is tool1.detects_mutation()

    tool2 = ReadTool()
    assert tool2.requires_document_lock() is tool2.detects_mutation()

    tool3 = ExplictMutateTool()
    assert tool3.requires_document_lock({"any": "args"}) is tool3.detects_mutation()


def test_requires_document_lock_default_forwards_arguments() -> None:
    class ArgAwareTool(ToolBase):
        name = "arg_aware"

        def detects_mutation(self, arguments: Any = None) -> bool:
            return arguments == {"w": 1}

        def execute(self, ctx: Any, **kwargs: Any) -> Any:
            pass

    tool = ArgAwareTool()
    assert tool.requires_document_lock({"w": 1}) is True
    assert tool.requires_document_lock({}) is False


def test_validate():
    tool = ValidTool()

    # Valid
    ok, err = tool.validate({"text": "hello"})
    assert ok is True
    assert err is None

    # Missing required
    ok, err = tool.validate({})
    assert ok is False
    assert "Missing required parameter: text" in err

    # Unknown param
    ok, err = tool.validate({"text": "hello", "extra": "bad"})
    assert ok is False
    assert "Unknown parameter: extra" in err


def test_validate_enum_error_lists_valid_options():
    class EnumTool(ToolBase):
        name = "enum_tool"
        description = "test"
        parameters = {"type": "object", "properties": {"region": {"type": "string", "enum": ["header", "footer", "first_header"]}}, "required": []}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    ok, err = EnumTool().validate({"region": "x"})
    assert ok is False
    assert err == "Invalid value for region: 'x'. Valid options: header, footer, first_header"


def test_validate_non_list_required():
    """required as a string (or other non-list) must not split into characters."""
    class StringRequiredTool(ToolBase):
        name = "string_required"
        description = "test"
        parameters = {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": "name",
        }
        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    tool = StringRequiredTool()
    ok, err = tool.validate({})
    assert ok is True
    assert err is None


def test_validate_empty_properties_rejects_unknown_kwargs():
    """Gemini/Groq can invent kwargs; empty properties must still reject them."""
    tool = AllDocTool()
    ok, err = tool.validate({"hallucinated": "yes"})
    assert ok is False
    assert err is not None
    assert "Unknown parameter: hallucinated" in err


def test_prepare_and_execute_accept_doc_type_and_caller_params():
    class _CollidingParamTool(ToolBase):
        name = "colliding_param_tool"
        description = "Accepts parameters named doc_type and caller."
        parameters = {
            "type": "object",
            "properties": {
                "doc_type": {"type": "string"},
                "caller": {"type": "string"},
            },
            "required": ["doc_type", "caller"],
        }

        def is_async(self) -> bool:
            return True

        def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
            return {"status": "ok", "args": dict(kwargs)}

    reg = ToolRegistry(services={})
    reg.register(_CollidingParamTool())
    ctx = ToolContext(doc=None, ctx=None, doc_type="writer", services={}, caller="chat")

    result = reg.execute("colliding_param_tool", ctx, doc_type="pdf", caller="external")
    assert result == {"status": "ok", "args": {"doc_type": "pdf", "caller": "external"}}


def test_execute_strips_unknown_kwargs_when_properties_empty():
    """Registry strip must treat properties {} as authoritative (same as validate)."""

    class CaptureTool(ToolBase):
        name = "capture_no_arg"
        description = "capture kwargs"
        parameters = {"type": "object", "properties": {}}
        uno_services = None

        def execute(self, ctx, **kwargs):
            return {"status": "ok", "kwargs": dict(kwargs)}

    reg = _make_registry(CaptureTool())
    ctx = _make_ctx("writer")
    result = reg.execute("capture_no_arg", ctx, hallucinated="yes")
    assert result["status"] == "ok"
    assert result["kwargs"] == {}


def test_execute_fills_schema_default_for_omitted_parameter():
    """Omitted optional parameters receive deep-copied schema defaults through execute."""

    class CaptureDefaultsTool(ToolBase):
        name = "capture_defaults"
        description = "capture defaults"
        parameters = {
            "type": "object",
            "properties": {
                "depth": {"type": "integer", "default": 1},
                "opts": {"type": "object", "default": {}},
            },
        }
        uno_services = None

        def execute(self, ctx, **kwargs):
            captured = dict(kwargs)
            captured["opts"] = dict(kwargs["opts"])
            kwargs["opts"]["x"] = 1
            return {"status": "ok", "kwargs": captured}

    reg = _make_registry(CaptureDefaultsTool())
    ctx = _make_ctx("writer")
    first = reg.execute("capture_defaults", ctx)
    assert first["status"] == "ok"
    assert first["kwargs"] == {"depth": 1, "opts": {}}

    second = reg.execute("capture_defaults", ctx)
    assert second["status"] == "ok"
    assert second["kwargs"] == {"depth": 1, "opts": {}}

    explicit = reg.execute("capture_defaults", ctx, depth=3)
    assert explicit["status"] == "ok"
    assert explicit["kwargs"]["depth"] == 3


def test_execute_leaves_parameter_without_default_omitted():
    """Properties without a schema default stay omitted even when caller passes None."""

    class CaptureThreeStateTool(ToolBase):
        name = "capture_three_state"
        description = "capture three-state"
        parameters = {
            "type": "object",
            "properties": {
                "occurrence": {"type": "integer"},
                "depth": {"type": "integer", "default": 1},
            },
        }
        uno_services = None

        def execute(self, ctx, **kwargs):
            return {"status": "ok", "kwargs": dict(kwargs)}

    reg = _make_registry(CaptureThreeStateTool())
    ctx = _make_ctx("writer")
    omitted = reg.execute("capture_three_state", ctx)
    assert omitted["status"] == "ok"
    assert "occurrence" not in omitted["kwargs"]
    assert omitted["kwargs"] == {"depth": 1}

    none_sent = reg.execute("capture_three_state", ctx, occurrence=None)
    assert none_sent["status"] == "ok"
    assert "occurrence" not in none_sent["kwargs"]


def test_get_collection():
    tool = ValidTool()

    # Missing getter
    doc_bad = object()
    res = tool.get_collection(doc_bad, "getMyItems")
    assert isinstance(res, dict)
    assert res["status"] == "error"

    # Valid getter
    doc_good = TestingFactory.create_doc(doc_type="writer", content=[], items={"a": 1})
    coll = tool.get_collection(doc_good, "getMyItems")
    assert not isinstance(coll, dict)
    assert coll.hasByName("a")

def test_get_item():
    tool = ValidTool()
    doc = TestingFactory.create_doc(doc_type="writer", items={"item1": "val1", "item2": "val2"})

    # Missing getter entirely
    res = tool.get_item(object(), "getMyItems", "item1")
    assert isinstance(res, dict)
    assert res["status"] == "error"

    # Item not found
    res = tool.get_item(doc, "getMyItems", "missing")
    assert isinstance(res, dict)
    assert res["status"] == "error"
    assert "missing" in res["message"]
    assert "available" in res["details"]
    assert "item1" in res["details"]["available"]

    # Item found
    res = tool.get_item(doc, "getMyItems", "item1")
    assert res == "val1"


def test_get_item_miss_includes_hint_and_similar():
    tool = ValidTool()
    doc = TestingFactory.create_doc(doc_type="writer", items={"Frame1": "v1", "Frame2": "v2"})

    res = tool.get_item(doc, "getMyItems", "Fram1", list_tool="frame_list")
    assert res["status"] == "error"
    assert res["details"]["available"]
    assert "frame_list" in res["details"]["hint"]
    assert "Frame1" in res["details"]["similar"]

# ── Tool Registry Tests ─────────────────────────────────────────────

class FakeTool(ToolBase):
    name = "fake_tool"
    description = "A fake tool"
    parameters = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    }
    uno_services = ["com.sun.star.text.TextDocument"]
    def execute(self, ctx, **kwargs):
        return {"status": "ok", "text": kwargs["text"]}

class AllDocTool(ToolBase):
    name = "universal_tool"
    description = "Works everywhere"
    parameters = {"type": "object", "properties": {}}
    uno_services = None
    def execute(self, ctx, **kwargs):
        return {"status": "ok"}

class RangeIndexTool(ToolBase):
    name = "range_index_tool"
    description = "Indexes range[0] the way Calc filter tools do"
    parameters = {
        "type": "object",
        "properties": {"range": {"type": "array", "items": {"type": "string"}}},
        "required": ["range"],
    }
    uno_services = None

    def execute(self, ctx, **kwargs):
        return {"status": "ok", "range": kwargs["range"], "first": kwargs["range"][0]}

class FailingTool(ToolBase):
    name = "fail_tool"
    description = "Always fails"
    parameters = {"type": "object", "properties": {}}
    def execute(self, ctx, **kwargs):
        raise RuntimeError("intentional failure")

def _make_registry(*tools):
    services = ServiceRegistry()
    reg = ToolRegistry(services)
    for t in tools:
        reg.register(t)
    return reg

def _make_ctx(doc_type="writer"):
    return TestingFactory.create_context(doc_type=doc_type)

class TestRegister:
    def test_auto_discover(self):
        mock_module = types.ModuleType("mock_module")

        class GoodTool(ToolBase):
            name = "good_tool"
            description = "A good tool"
            def execute(self, ctx, **kwargs): pass
        GoodTool.__module__ = "mock_module"

        class AnotherTool(ToolBase):
            name = "another_tool"
            description = "Another tool"
            def execute(self, ctx, **kwargs): pass
        AnotherTool.__module__ = "mock_module"

        class AbstractTool(ToolBase): pass
        AbstractTool.__module__ = "mock_module"

        class DummyTool(ToolBaseDummy):
            name = "dummy_tool"
            def execute(self, ctx, **kwargs): pass
        DummyTool.__module__ = "mock_module"

        class ImportedTool(ToolBase):
            name = "imported_tool"
            def execute(self, ctx, **kwargs): pass
        ImportedTool.__module__ = "other_module"

        mock_module.GoodTool = GoodTool
        mock_module.AnotherTool = AnotherTool
        mock_module.AbstractTool = AbstractTool
        mock_module.DummyTool = DummyTool
        mock_module.ImportedTool = ImportedTool
        mock_module.NotATool = object()

        reg = _make_registry()
        reg.auto_discover(mock_module)

        assert reg.get("good_tool") is not None
        assert reg.get("another_tool") is not None
        assert reg.get("dummy_tool") is None
        assert reg.get("imported_tool") is None
        assert len(reg.tool_names) == 2

    def test_register_and_get(self):
        reg = _make_registry(FakeTool())
        assert reg.get("fake_tool") is not None
        assert reg.get("missing") is None

    def test_register_rejects_same_name_from_different_class(self):
        def _exec(self, ctx, **kwargs):
            return {"status": "ok"}

        DrawCls = type("UpsertShape", (ToolBase,), {"name": "shape_upsert", "description": "draw", "execute": _exec})
        DrawCls.__module__ = "plugin.draw.shapes"
        OtherCls = type("UpsertShape", (ToolBase,), {"name": "shape_upsert", "description": "other", "execute": _exec})
        OtherCls.__module__ = "plugin.other.shapes"
        reg = ToolRegistry(ServiceRegistry())
        reg.register(DrawCls())
        with pytest.raises(ValueError, match="duplicate tool name 'shape_upsert'"):
            reg.register(OtherCls())
        assert reg.get("shape_upsert").description == "draw"

    def test_auto_discover_raises_on_duplicate_name(self):
        def _exec(self, ctx, **kwargs):
            return {"status": "ok"}

        mod = types.ModuleType("plugin.fake_dup_mod")
        DupTool = type("DupTool", (ToolBase,), {"name": "fake_tool", "description": "dup", "execute": _exec})
        DupTool.__module__ = mod.__name__
        mod.DupTool = DupTool  # type: ignore[attr-defined]

        reg = _make_registry(FakeTool())
        with pytest.raises(ValueError, match="duplicate tool name 'fake_tool'"):
            reg.auto_discover(mod)

class TestDocTypeFiltering:
    def test_tools_for_writer(self):
        reg = _make_registry(FakeTool(), AllDocTool())
        names = [t.name for t in reg.get_tools(doc=TestingFactory.create_doc(doc_type="writer"))]
        assert "fake_tool" in names
        assert "universal_tool" in names

    def test_tools_for_calc_excludes_writer_only(self):
        reg = _make_registry(FakeTool(), AllDocTool())
        names = [t.name for t in reg.get_tools(doc=TestingFactory.create_doc(doc_type="calc"))]
        assert "fake_tool" not in names
        assert "universal_tool" in names

    def test_tools_for_none_returns_universal_only(self):
        reg = _make_registry(FakeTool(), AllDocTool())
        names = [t.name for t in reg.get_tools(doc=None)]
        assert names == ["universal_tool"]

class TestExecute:
    def test_string_range_is_wrapped_before_execute(self):
        reg = _make_registry(RangeIndexTool())
        ctx = _make_ctx()
        result = reg.execute("range_index_tool", ctx, range="A1:D20")
        assert result["status"] == "ok"
        assert result["range"] == ["A1:D20"]
        assert result["first"] == "A1:D20"

        listed = reg.execute("range_index_tool", ctx, range=["B2:C3"])
        assert listed["range"] == ["B2:C3"]

    def test_successful_execution(self):
        reg = _make_registry(FakeTool())
        ctx = _make_ctx("writer")
        result = reg.execute("fake_tool", ctx, text="hello")
        assert result == {"status": "ok", "text": "hello"}

    def test_unknown_tool_returns_error(self):
        # Unknown names (including hallucinated ones and the 'unnamed_tool' sentinel
        # from blank tool-name calls) must return a structured error so the model
        # gets actionable feedback rather than an opaque traceback.
        reg = _make_registry()
        ctx = _make_ctx()
        result = reg.execute("nope", ctx)
        assert result["status"] == "error"
        assert result.get("code") == "UNKNOWN_TOOL"
        assert "nope" in result.get("message", "")
        assert result.get("details", {}).get("tool_name") == "nope"

    def test_unknown_tool_suggests_close_offered_names(self):
        class CalcOnlyTool(FakeTool):
            name = "fake_tool_calc"
            doc_types = ("calc",)
            uno_services = ["com.sun.star.sheet.SpreadsheetDocument"]

        class SpecializedWriterTool(FakeTool):
            name = "fake_tools"
            tier = "specialized"

        reg = _make_registry(FakeTool(), CalcOnlyTool(), SpecializedWriterTool())
        ctx = _make_ctx("writer")
        result = reg.execute("fake_tol", ctx)
        assert result["status"] == "error"
        assert result.get("code") == "UNKNOWN_TOOL"
        assert result.get("details", {}).get("suggestions") == ["fake_tool"]
        assert "fake_tool" in result.get("message", "")

    def test_unknown_tool_without_close_name_has_empty_suggestions(self):
        reg = _make_registry(FakeTool())
        ctx = _make_ctx("writer")
        result = reg.execute("zzz", ctx)
        assert result["status"] == "error"
        assert result.get("code") == "UNKNOWN_TOOL"
        assert result.get("details", {}).get("suggestions") == []


    def test_incompatible_doc_type_returns_unsupported_document(self):
        reg = _make_registry(FakeTool())
        ctx = _make_ctx("calc")
        result = reg.execute("fake_tool", ctx, text="x")
        assert result["status"] == "error"
        assert result.get("code") == "UNSUPPORTED_DOCUMENT"
        assert "fake_tool" in result.get("message", "")
        assert result.get("details", {}).get("tool_name") == "fake_tool"

    def test_string_range_stays_string_when_schema_is_not_array(self):
        class StringRangeTool(ToolBase):
            name = "string_range_tool"
            description = "range is a string, not an array"
            parameters = {
                "type": "object",
                "properties": {"range": {"type": "string"}},
                "required": ["range"],
            }
            uno_services = None

            def execute(self, ctx, **kwargs):
                return {"status": "ok", "range": kwargs["range"]}

        reg = _make_registry(StringRangeTool())
        ctx = _make_ctx()
        result = reg.execute("string_range_tool", ctx, range="A1:D20")
        assert result["status"] == "ok"
        assert result["range"] == "A1:D20"

    def test_unknown_schema_type_name_is_rejected(self):
        class WeirdType(ToolBase):
            name = "weird_type"
            description = "type str is not JSON Schema"
            parameters = {"type": "object", "properties": {"arg1": {"type": "str"}}, "required": ["arg1"]}
            uno_services = None

            def execute(self, ctx, **kwargs):
                return {"status": "ok"}

        reg = _make_registry(WeirdType())
        result = reg.execute("weird_type", _make_ctx(), arg1="x")
        assert result["status"] == "error"
        assert result["code"] == "VALIDATION_ERROR"

    def test_string_range_kept_when_schema_type_lists_string_and_array(self):
        class ListedRangeTool(ToolBase):
            name = "listed_range_tool"
            description = "range type is a list that includes string and array"
            parameters = {
                "type": "object",
                "properties": {"range": {"type": ["string", "array"], "items": {"type": "string"}}},
                "required": ["range"],
            }
            uno_services = None

            def execute(self, ctx, **kwargs):
                return {"status": "ok", "range": kwargs["range"]}

        reg = _make_registry(ListedRangeTool())
        ctx = _make_ctx()
        result = reg.execute("listed_range_tool", ctx, range="A1:D20")
        assert result["range"] == "A1:D20"

    def test_validation_failure_returns_error(self):
        reg = _make_registry(FakeTool())
        ctx = _make_ctx("writer")
        result = reg.execute("fake_tool", ctx)  # missing 'text'
        assert result["status"] == "error"
        assert result.get("code") == "VALIDATION_ERROR"
        assert "Missing required" in result.get("error", result.get("message", ""))
        assert result.get("details", {}).get("tool_name") == "fake_tool"

    def test_execution_failure_returns_error(self):
        reg = _make_registry(FailingTool())
        ctx = _make_ctx("writer")
        result = reg.execute("fail_tool", ctx)
        assert result["status"] == "error"
        assert "intentional failure" in result.get("error", result.get("message", ""))

    def test_execution_wrong_type_returns_error(self):
        class TypeCheckingTool(ToolBase):
            name = "type_checker"
            description = "Checks type"
            parameters = {"type": "object", "properties": {"text": {"type": "string"}}}
            def execute(self, ctx, **kwargs):
                text = kwargs.get("text")
                if not isinstance(text, str):
                    raise TypeError("text must be a string")
                return {"status": "ok", "text": text}

        reg = _make_registry(TypeCheckingTool())
        ctx = _make_ctx("writer")
        result = reg.execute("type_checker", ctx, text=["not", "a", "string"])
        assert result["status"] == "error"
        assert result.get("code") == "VALIDATION_ERROR"
        assert "Invalid type for text: expected string, got list" in result.get("message", "")

    def test_optional_json_null_is_omitted_unless_schema_allows_null(self):
        class OptionalTool(ToolBase):
            name = "optional_tool"
            description = "x"
            parameters = {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "limit": {"type": "integer"},
                    "nullable_union": {"type": ["string", "array", "null"], "default": "fallback"},
                    "nullable_enum": {"type": ["string", "null"], "enum": ["a", None]},
                },
                "required": ["text"],
            }

            def execute(self, ctx, **kwargs):
                return {"status": "ok", "kwargs": kwargs}

        reg = _make_registry(OptionalTool())
        ctx = _make_ctx("writer")
        result = reg.execute(
            "optional_tool",
            ctx,
            text="hi",
            limit=None,
            nullable_union=None,
            nullable_enum=None,
        )
        assert result == {
            "status": "ok",
            "kwargs": {"text": "hi", "nullable_union": None, "nullable_enum": None},
        }

    def test_validate_accepts_kept_null_for_nullable_properties(self):
        class RemoteNullableTool(ToolBase):
            name = "remote_nullable_tool"
            description = "x"
            fills_schema_defaults = False
            parameters = {
                "type": "object",
                "properties": {
                    "q": {"type": "string"},
                    "lang": {"type": "string", "nullable": True},
                    "mode": {"type": "string", "enum": ["a", "b"], "nullable": True},
                    "req_n": {"type": "integer", "nullable": True},
                },
                "required": ["q", "req_n"],
            }

            def execute(self, ctx, **kwargs):
                return {"status": "ok", "kwargs": kwargs}

        reg = _make_registry(RemoteNullableTool())
        ctx = _make_ctx("writer")
        result = reg.execute("remote_nullable_tool", ctx, q="x", lang=None, mode=None, req_n=None)
        assert result == {
            "status": "ok",
            "kwargs": {"q": "x", "lang": None, "mode": None, "req_n": None},
        }

    def test_required_json_null_still_fails_validation(self):
        reg = _make_registry(FakeTool())
        ctx = _make_ctx("writer")
        result = reg.execute("fake_tool", ctx, text=None)
        assert result["status"] == "error"
        assert result.get("code") == "VALIDATION_ERROR"

class TestExcludeSpecializedTiers:
    def test_default_excludes_specialized_tier(self):
        class SpecTool(ToolBase):
            name = "spec_tool"
            description = "x"
            parameters = {"type": "object", "properties": {}}
            tier = "specialized"
            def execute(self, ctx, **kwargs): return {"status": "ok"}

        reg = _make_registry(FakeTool(), SpecTool())
        names = [t.name for t in reg.get_tools(doc=TestingFactory.create_doc(doc_type="writer"))]
        assert "fake_tool" in names
        assert "spec_tool" not in names

    def test_exclude_tiers_empty_includes_specialized(self):
        class SpecTool(ToolBase):
            name = "spec_tool"
            description = "x"
            parameters = {"type": "object", "properties": {}}
            tier = "specialized"
            def execute(self, ctx, **kwargs): return {"status": "ok"}

        reg = _make_registry(FakeTool(), SpecTool())
        names = [t.name for t in reg.get_tools(doc=TestingFactory.create_doc(doc_type="writer"), exclude_tiers=())]
        assert "fake_tool" in names
        assert "spec_tool" in names

class TestChartToolsSpecializedTier:
    """chart_* tools are specialized on all apps; use delegate domain=charts."""

    _CHART_TOOL_NAMES = frozenset({"chart_list", "chart_get_info", "chart_upsert", "chart_delete"})

    @pytest.fixture
    def chart_registry(self):
        from plugin.calc.charts import ChartList, ChartGetInfo, ChartUpsert, ChartDelete

        return _make_registry(ChartList(), ChartGetInfo(), ChartUpsert(), ChartDelete())

    @pytest.mark.parametrize(
        "doc_type",
        [
            pytest.param("calc", id="test_chart_tools_hidden_from_main_chat_calc"),
            pytest.param("writer", id="test_chart_tools_hidden_from_main_chat_writer"),
        ],
    )
    def test_chart_tools_hidden_from_main_chat(self, chart_registry, doc_type):
        doc = TestingFactory.create_doc(doc_type=doc_type, content=[])
        names = {t.name for t in chart_registry.get_tools(doc=doc)}
        assert names.isdisjoint(self._CHART_TOOL_NAMES)

    def test_chart_tools_in_charts_domain_calc(self, chart_registry):
        doc = TestingFactory.create_doc(doc_type="calc", content=[])
        names = {t.name for t in chart_registry.get_tools(doc=doc, active_domain="charts")}
        assert names == self._CHART_TOOL_NAMES

    def test_chart_tools_openai_schema_excluded_by_default(self, chart_registry):
        doc = TestingFactory.create_doc(doc_type="calc", content=[])
        tool_names = {s["function"]["name"] for s in chart_registry.get_schemas("openai", doc=doc)}
        assert tool_names.isdisjoint(self._CHART_TOOL_NAMES)

    def test_skinny_chart_tools_discovered(self):
        import plugin.calc.charts as calc_charts

        reg = _make_registry()
        reg.auto_discover(calc_charts)

        for name in self._CHART_TOOL_NAMES:
            assert reg.get(name) is not None, f"{name} should be registered"

        doc = TestingFactory.create_doc(doc_type="calc", content=[])
        domain_names = {t.name for t in reg.get_tools(doc=doc, active_domain="charts")}
        assert domain_names == self._CHART_TOOL_NAMES

    @pytest.mark.parametrize("domain", ["shapes", "charts"])
    @pytest.mark.parametrize(
        ("doc_type", "service", "readers"),
        [
            ("writer", "com.sun.star.text.TextDocument", {"get_content", "get_tree"}),
            ("calc", "com.sun.star.sheet.SpreadsheetDocument", {"get_sheet_summary", "read_range"}),
            ("draw", "com.sun.star.drawing.DrawingDocument", set()),
            ("impress", "com.sun.star.presentation.PresentationDocument", set()),
        ],
    )
    def test_shared_domain_gets_only_this_documents_readers(self, domain, doc_type, service, readers):
        import plugin.calc.charts as calc_charts
        import plugin.draw.shapes as draw_shapes
        from plugin.calc.cells import ReadCellRange
        from plugin.calc.sheets import GetSheetSummary
        from plugin.writer.get_document_content import GetDocumentContent
        from plugin.writer.outline import GetDocumentTree

        reg = _make_registry(GetDocumentContent(), GetDocumentTree(), GetSheetSummary(), ReadCellRange())
        reg.auto_discover(draw_shapes)
        reg.auto_discover(calc_charts)

        tools = reg.get_tools(
            doc_type=doc_type,
            uno_services_supported=frozenset({service}),
            active_domain=domain,
            exclude_tiers=(),
        )
        prefix = "shape_" if domain == "shapes" else "chart_"
        non_domain = {t.name for t in tools if not t.name.startswith(prefix)}
        expected = readers | ({"page_get_info"} if domain == "shapes" and doc_type != "calc" else set())
        assert non_domain == expected

    def test_required_core_tools_includes_one_specialized_peer(self):
        """A domain may name one specialized tool from another domain."""
        from plugin.writer.specialized_base import ToolWriterSpecialBase

        def _ok(self, ctx, **kwargs):
            return {"status": "ok"}

        class PageTool(ToolWriterSpecialBase):
            name = "page_example"
            description = "page tool"
            parameters = {"type": "object", "properties": {}}
            specialized_domain = "page_peer_test"
            required_core_tools = frozenset(["style_peer", "get_content", "finish_control"])
            execute = _ok

        class StylePeer(ToolWriterSpecialBase):
            name = "style_peer"
            description = "styles peer"
            parameters = {"type": "object", "properties": {}}
            specialized_domain = "styles_peer_test"
            execute = _ok

        class StyleSibling(ToolWriterSpecialBase):
            name = "style_sibling"
            description = "styles sibling"
            parameters = {"type": "object", "properties": {}}
            specialized_domain = "styles_peer_test"
            execute = _ok

        class CoreReader(ToolBase):
            name = "get_content"
            description = "read"
            parameters = {"type": "object", "properties": {}}
            tier = "core"
            requires_document = False
            execute = _ok

        class FinishControl(ToolBase):
            name = "finish_control"
            description = "not a peer tool"
            parameters = {"type": "object", "properties": {}}
            tier = "specialized_control"
            requires_document = False
            execute = _ok

        reg = _make_registry(PageTool(), StylePeer(), StyleSibling(), CoreReader(), FinishControl())
        hidden = {t.name for t in reg.get_tools(filter_doc_type=False)}
        assert "style_peer" not in hidden
        assert "style_sibling" not in hidden
        assert "page_example" not in hidden

        names = {t.name for t in reg.get_tools(active_domain="page_peer_test", filter_doc_type=False)}
        assert "page_example" in names
        assert "style_peer" in names
        assert "get_content" in names
        assert "style_sibling" not in names
        assert "finish_control" not in names

    def test_chart_list_dispatches_to_list_charts(self):
        from plugin.calc.charts import ChartList

        ctx = TestingFactory.create_context(doc_type="calc")
        tool = ChartList()
        with patch("plugin.calc.charts.list_charts") as mock_list:
            mock_list.return_value = {"status": "ok", "charts": [], "count": 0}
            res = tool.execute(ctx)
        assert res["status"] == "ok"
        assert res["count"] == 0
        mock_list.assert_called_once_with(ctx)


class TestLibrarianToolVisibility:
    def test_librarian_tools_are_hidden_by_default_in_main_chat_schema(self):
        from plugin.chatbot.librarian import LibrarianOnboardingTool

        class VisibleTool(ToolBase):
            name = "visible_tool"
            description = "Visible tool"
            parameters = {"type": "object", "properties": {}}
            uno_services = None
            def execute(self, ctx, **kwargs): return {"status": "ok"}

        reg = _make_registry(
            VisibleTool(),
            LibrarianOnboardingTool(),
        )

        schemas = reg.get_schemas("openai", doc=TestingFactory.create_doc(doc_type="writer"))
        tool_names = {s["function"]["name"] for s in schemas}

        assert "visible_tool" in tool_names
        assert "librarian_onboarding" not in tool_names
        assert "reply_to_user" not in tool_names

class TestSchemas:
    def test_openai_schemas(self):
        reg = _make_registry(FakeTool())
        schemas = reg.get_schemas("openai", doc=TestingFactory.create_doc(doc_type="writer"))
        assert len(schemas) == 1
        s = schemas[0]
        assert s["type"] == "function"
        assert s["function"]["name"] == "fake_tool"

    def test_mcp_schemas(self):
        reg = _make_registry(FakeTool())
        schemas = reg.get_schemas("mcp", doc=TestingFactory.create_doc(doc_type="writer"))
        assert len(schemas) == 1
        s = schemas[0]
        assert s["name"] == "fake_tool"
        assert "inputSchema" in s

    @patch("plugin.scripting.venv_diagnostics._run_named_json_probe")
    def test_get_schemas_openai_does_not_subprocess_probe_vision(self, mock_probe):
        """Regression: Send path must not import-probe the venv on get_schemas."""
        reg = _make_registry(FakeTool())
        ctx = MagicMock()
        with patch("plugin.vision.vision_availability.configured_venv_python", return_value="/venv/bin/python"):
            reg.get_schemas("openai", doc=TestingFactory.create_doc(doc_type="writer"), ctx=ctx)
        mock_probe.assert_not_called()

class TestExecuteKwargsAndFailure:
    def test_execute_strips_extra_kwargs(self):
        class ToolWithParams(ToolBase):
            name = "tool_with_params"
            description = "Tool with params"
            parameters = {"type": "object", "properties": {"arg1": {"type": "string"}}}
            uno_services = ["com.sun.star.text.TextDocument"]
            def execute(self, ctx, **kwargs): return {"status": "success", "got": dict(kwargs)}

        services = ServiceRegistry()
        reg = ToolRegistry(services)
        reg.register(ToolWithParams())

        ctx = ToolContext(doc=TestingFactory.create_doc(doc_type="writer"), ctx=None, doc_type="writer", services=services, caller="test")
        result = reg.execute("tool_with_params", ctx, arg1="val1", extra="ignored")

        assert result["status"] == "success"
        assert result["got"] == {"arg1": "val1"}
        # #25: a dropped argument is reported instead of vanishing (paragraph_index on image_insert).
        assert result["ignored_parameters"] == ["extra"]
        assert "ignored_parameters" not in reg.execute("tool_with_params", ctx, arg1="val1")

    def test_validation_error_lists_dropped_kwargs(self):
        class ToolNeedsIndex(ToolBase):
            name = "tool_needs_index"
            description = "Tool with a required param"
            parameters = {"type": "object", "properties": {"index": {"type": "integer"}}, "required": ["index"]}
            uno_services = ["com.sun.star.text.TextDocument"]
            def execute(self, ctx, **kwargs): return {"status": "ok"}

        services = ServiceRegistry()
        reg = ToolRegistry(services)
        reg.register(ToolNeedsIndex())
        ctx = ToolContext(doc=TestingFactory.create_doc(doc_type="writer"), ctx=None, doc_type="writer", services=services, caller="test")
        result = reg.execute("tool_needs_index", ctx, paragraph_index=3)
        assert result["code"] == "VALIDATION_ERROR"
        assert result["details"]["ignored_parameters"] == ["paragraph_index"]

    def test_execute_coerces_write_formula_range_array_and_number(self):
        from plugin.calc.cells import WriteCellRange

        values_schema = WriteCellRange.parameters["properties"]["values"]

        class WriteFormulaRange(ToolBase):
            name = "write_range"
            description = "write"
            parameters = {
                "type": "object",
                "properties": {
                    "range": {"type": "array", "items": {"type": "string"}},
                    "values": values_schema,
                },
                "required": ["range"],
            }
            uno_services = ["com.sun.star.text.TextDocument"]

            def execute(self, ctx, **kwargs):
                return {"status": "ok", "values": kwargs.get("values")}

        services = ServiceRegistry()
        reg = ToolRegistry(services)
        reg.register(WriteFormulaRange())
        ctx = ToolContext(
            doc=TestingFactory.create_doc(doc_type="writer"),
            ctx=None,
            doc_type="writer",
            services=services,
            caller="mcp",
        )

        listed = reg.execute("write_range", ctx, range=["A1:B1"], values=["a", "b"])
        assert listed["status"] == "ok"
        assert listed["values"] == ["a", "b"]

        number = reg.execute("write_range", ctx, range=["A1"], values=3)
        assert number["values"] == "3"

        empty = reg.execute("write_range", ctx, range=["A1"], values=[])
        assert empty["values"] == []

        # A plain string parameter must still reject a list.
        class StringArg(ToolBase):
            name = "string_arg"
            description = "string only"
            parameters = {"type": "object", "properties": {"arg1": {"type": "string"}}}
            uno_services = ["com.sun.star.text.TextDocument"]

            def execute(self, ctx, **kwargs):
                return {"status": "ok"}

        reg.register(StringArg())
        writer_ctx = ToolContext(
            doc=TestingFactory.create_doc(doc_type="writer"),
            ctx=None,
            doc_type="writer",
            services=services,
            caller="mcp",
        )
        rejected = reg.execute("string_arg", writer_ctx, arg1=["nope"])
        assert rejected["status"] == "error"
        assert rejected["code"] == "VALIDATION_ERROR"

    def test_execute_failure_returns_error_dict(self):
        class FailingToolWithParams(ToolBase):
            name = "failing_tool_with_params"
            description = "Tool with params that fails"
            parameters = {"type": "object", "properties": {"arg1": {"type": "string"}}}
            uno_services = ["com.sun.star.text.TextDocument"]
            def execute(self, ctx, **kwargs): raise RuntimeError("something went wrong")

        services = ServiceRegistry()
        reg = ToolRegistry(services)
        reg.register(FailingToolWithParams())

        ctx = ToolContext(doc=TestingFactory.create_doc(doc_type="writer"), ctx=None, doc_type="writer", services=services, caller="test")
        result = reg.execute("failing_tool_with_params", ctx, arg1="val1")

        assert result["status"] == "error"
        assert "something went wrong" in result["message"]

class TestToolIsolation:
    def test_tool_execution_error(self):
        class FailingTool(ToolBase):
            name = "test_fail"
            description = "x"
            parameters = {"type": "object", "properties": {}}
            def execute(self, ctx, **kwargs): raise ValueError("Test error")

        registry = ToolRegistry(services={})
        registry.register(FailingTool())

        class DummyContext:
            doc = None
            doc_type = None
            caller = None
            uno_services_supported = frozenset()
            read_only_target = False
        result = registry.execute("test_fail", DummyContext())
        assert result["status"] == "error"
        assert "Test error" in result["details"]["original_error"]
        assert result["code"] == "TOOL_EXECUTION_ERROR"

    def test_execute_safe_document_disposed(self):
        from plugin.framework.errors import DocumentDisposedError

        class DeadTool(ToolBase):
            name = "test_dead"
            description = "x"
            parameters = {"type": "object", "properties": {}}

            def is_async(self):
                return True

            def execute(self, ctx, **kwargs):
                raise DocumentDisposedError("gone")

        class DummyContext:
            doc = None
            doc_type = None
            caller = None
            uno_services_supported = frozenset()
            read_only_target = False

        result = DeadTool().execute_safe(DummyContext())
        assert result["status"] == "error"
        assert result["code"] == "DOCUMENT_DISPOSED"

    def test_execute_safe_document_disposed_message_attribute(self):
        class DisposedException(Exception):
            def __init__(self, message: str):
                super().__init__("")
                self.Message = message

            def __str__(self):
                return ""

        class DeadTool(ToolBase):
            name = "test_dead_message"
            description = "x"
            parameters = {"type": "object", "properties": {}}

            def is_async(self):
                return True

            def execute(self, ctx, **kwargs):
                raise DisposedException("Document bridge disposed")

        class DummyContext:
            doc = None
            doc_type = None
            caller = None
            uno_services_supported = frozenset()
            read_only_target = False

        result = DeadTool().execute_safe(DummyContext())
        assert result["status"] == "error"
        assert result["code"] == "DOCUMENT_DISPOSED"
        assert result["details"]["original_error"] == "Document bridge disposed"

    def test_execute_safe_keeps_writeragent_exception_code(self):
        from plugin.framework.errors import ConfigError

        class DeniedTool(ToolBase):
            name = "test_denied"
            description = "x"
            parameters = {"type": "object", "properties": {}}

            def is_async(self):
                return True

            def execute(self, ctx, **kwargs):
                raise ConfigError("nope", details={"reason": "user"})

        class DummyContext:
            doc = None
            doc_type = None
            caller = None
            uno_services_supported = frozenset()
            read_only_target = False

        result = DeniedTool().execute_safe(DummyContext())
        assert result["status"] == "error"
        assert result["code"] == "CONFIG_ERROR"
        assert result["message"] == "nope"
        assert result["details"]["reason"] == "user"

    def test_execute_safe_bare_runtime_exception_live_doc(self):
        """Image insert's empty RuntimeException must not become DOCUMENT_DISPOSED."""

        class BareRuntimeException(Exception):
            pass

        class LiveDoc:
            def getURL(self):
                return ""

        class InsertTool(ToolBase):
            name = "image_generate"
            description = "x"
            parameters = {"type": "object", "properties": {}}

            def is_async(self):
                return True

            def execute(self, ctx, **kwargs):
                raise BareRuntimeException("")

        class LiveContext:
            doc = LiveDoc()
            doc_type = "writer"
            caller = None

        result = InsertTool().execute_safe(LiveContext())
        assert result["status"] == "error"
        assert result["code"] == "TOOL_EXECUTION_ERROR"
        assert "Document was closed" not in result["message"]
        assert "BareRuntimeException" in result["message"]

    def test_execute_safe_uses_uno_message_attribute(self):
        class CustomUnoException(Exception):
            def __init__(self, message: str):
                super().__init__("")
                self.Message = message

            def __str__(self) -> str:
                return ""

        class LiveDoc:
            def getURL(self):
                return ""

        class FailingAsyncTool(ToolBase):
            name = "failing_async"
            description = "x"
            parameters = {"type": "object", "properties": {}}

            def is_async(self):
                return True

            def execute(self, ctx, **kwargs):
                raise CustomUnoException("sheet is protected")

        class LiveContext:
            doc = LiveDoc()
            doc_type = "writer"
            caller = None

        result = FailingAsyncTool().execute_safe(LiveContext())
        assert result["status"] == "error"
        assert result["code"] == "TOOL_EXECUTION_ERROR"
        assert "sheet is protected" in result["message"]
        assert result["details"]["original_error"] == "sheet is protected"
        assert "Document was closed" not in result["message"]

    def test_execute_safe_async_off_main_thread_probe_skipped(self):
        """From a background thread, an async tool must not probe the live doc model."""
        class BareRuntimeException(Exception):
            pass

        class RecordingDoc:
            def __init__(self):
                self.calls = []

            def getURL(self):
                self.calls.append("getURL")
                return ""

        class FailingAsyncTool(ToolBase):
            name = "async_probe_tool"
            description = "test"
            parameters = {"type": "object", "properties": {}}

            def __init__(self, exc_to_raise):
                super().__init__()
                self.exc_to_raise = exc_to_raise

            def is_async(self):
                return True

            def execute(self, ctx, **kwargs):
                raise self.exc_to_raise

        doc1 = RecordingDoc()
        ctx1 = MagicMock()
        ctx1.doc = doc1

        res_box1 = {}
        def run_runtime():
            res_box1["res"] = FailingAsyncTool(BareRuntimeException("err")).execute_safe(ctx1)

        t1 = threading.Thread(target=run_runtime)
        t1.start()
        t1.join()

        assert res_box1["res"]["status"] == "error"
        assert res_box1["res"]["code"] == "TOOL_EXECUTION_ERROR"
        assert doc1.calls == []  # Not called!

        doc2 = RecordingDoc()
        ctx2 = MagicMock()
        ctx2.doc = doc2

        res_box2 = {}
        def run_disposed():
            res_box2["res"] = FailingAsyncTool(DisposedException("gone")).execute_safe(ctx2)

        t2 = threading.Thread(target=run_disposed)
        t2.start()
        t2.join()

        assert res_box2["res"]["status"] == "error"
        assert res_box2["res"]["code"] == "DOCUMENT_DISPOSED"
        assert doc2.calls == []  # Not called!

    def test_tool_timeout(self):
        class SlowTool(ToolBase):
            name = "test_slow"
            description = "x"
            timeout = 0.1
            parameters = {"type": "object", "properties": {}}
            def is_async(self): return True
            def execute(self, ctx, **kwargs):
                time.sleep(2)
                return {"status": "ok"}

        registry = ToolRegistry(services={})
        registry.register(SlowTool())
        class DummyContext:
            doc = None
            doc_type = None
            caller = None
            uno_services_supported = frozenset()
            read_only_target = False
        result = registry.execute("test_slow", DummyContext())
        assert result["status"] == "error"
        assert result["code"] == "TOOL_TIMEOUT"
        assert result.get("details", {}).get("tool_name") == "test_slow"

    def test_tool_timeout_does_not_cancel_the_send(self):
        """A tool timeout must return TOOL_TIMEOUT without cancelling the send.

        Calling ``send_cancellation.cancel()`` on timeout makes the drain stop
        checker discard the error dict, so the turn waits for TOOL_DONE instead
        of returning TOOL_TIMEOUT. The worker is already abandoned; the caller
        must deliver the timeout without cancelling the send.
        """
        from plugin.framework.send_cancellation import SendCancellation

        release = threading.Event()
        scope = SendCancellation()

        class SlowTool(ToolBase):
            name = "test_slow_cancel"
            description = "x"
            timeout = 0.05
            parameters = {"type": "object", "properties": {}}

            def is_async(self):
                return True

            def execute(self, ctx, **kwargs):
                release.wait(timeout=5)
                return {"status": "ok"}

        registry = ToolRegistry(services={})
        registry.register(SlowTool())
        ctx = ToolContext(doc=None, ctx=None, doc_type="writer", services={}, send_cancellation=scope)
        try:
            result = registry.execute("test_slow_cancel", ctx)
        finally:
            release.set()
        assert result["status"] == "error"
        assert result["code"] == "TOOL_TIMEOUT"
        assert scope.is_cancelled() is False

    def test_queued_result_not_timeout_while_worker_unwinds(self):
        """A finished tool must not be TOOL_TIMEOUT while its thread unwinds."""
        applied: list[str] = []

        class Mutate(ToolBase):
            name = "mutate_then_unwind"
            description = "x"
            # A generous timeout avoids spurious TOOL_TIMEOUT on slow CI before
            # the worker queues its result. 10s stays below release.wait(30s), so
            # a regression that waits for thread exit still times out.
            timeout = 10.0
            parameters = {"type": "object", "properties": {}}

            def is_async(self):
                return True

            def execute(self, ctx, **kwargs):
                applied.append("applied")
                return {"status": "ok", "applied": True}

        import plugin.framework.worker_pool as worker_pool

        original = worker_pool.thread_guard.set_background_task
        entered = threading.Event()
        release = threading.Event()

        def block_unwind(name):
            # Block the dedicated thread after the result is queued, which is
            # the run_in_background finally that clears the task tag.
            if name is None and threading.current_thread().name.startswith("tool-timeout-"):
                entered.set()
                release.wait(timeout=30)
            original(name)

        registry = ToolRegistry(services={})
        registry.register(Mutate())

        class DummyContext:
            doc = None
            doc_type = None
            caller = None
            uno_services_supported = frozenset()
            read_only_target = False

        try:
            with patch.object(worker_pool.thread_guard, "set_background_task", block_unwind):
                result = registry.execute("mutate_then_unwind", DummyContext())
                assert entered.wait(timeout=30)
            assert result["status"] == "ok"
            assert result["applied"] is True
            assert applied == ["applied"]
        finally:
            release.set()

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    @pytest.mark.parametrize("exc_type", [SystemExit, KeyboardInterrupt, GeneratorExit])
    def test_timeout_worker_baseexception_unblocks(self, exc_type):
        class Boom(ToolBase):
            name = "boom_base"
            description = "x"
            timeout = 2
            parameters = {"type": "object", "properties": {}}

            def is_async(self):
                return True

            def execute(self, ctx, **kwargs):
                raise exc_type("stopped")

        registry = ToolRegistry(services={})
        registry.register(Boom())

        class DummyContext:
            doc = None
            doc_type = None
            caller = None
            uno_services_supported = frozenset()
            read_only_target = False

        box: dict = {}

        def run():
            try:
                box["result"] = registry.execute("boom_base", DummyContext())
            except BaseException as exc:
                box["raised"] = type(exc).__name__

        # Daemon so a regression that blocks on result_queue.get() cannot
        # hang the suite; join is the assertion that the caller returned.
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(2)
        assert not worker.is_alive()
        # The tool thread re-raises after queueing the error; let it die inside
        # this test so its thread-exception warning is not pinned on the next one.
        for t in threading.enumerate():
            if t.name == "tool-timeout-boom_base":
                t.join(2)
        assert "raised" not in box
        result = box["result"]
        assert result["status"] == "error"
        assert result["code"] == "TOOL_WORKER_EXIT"
        assert exc_type.__name__ in result["message"]
        assert result["details"]["error_type"] == exc_type.__name__

    def test_dead_timeout_worker_without_result_does_not_block(self):
        class _Dead:
            def join(self, timeout=None):
                return None

            def is_alive(self):
                return False

        registry = ToolRegistry(services={})
        box: dict = {}

        def run():
            box["result"] = registry._execute_with_timeout(lambda **kwargs: {"status": "ok"}, timeout=1, tool_name="dead_worker")

        with patch("plugin.framework.tool.run_in_background", return_value=_Dead()):
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            worker.join(2)
        assert not worker.is_alive()
        result = box["result"]
        assert result["status"] == "error"
        assert result["code"] == "TOOL_WORKER_EXIT"

    def test_timeout_worker_reraises_exception(self):
        registry = ToolRegistry(services={})

        def boom(**kwargs):
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            registry._execute_with_timeout(boom, timeout=2, tool_name="raises")

    def test_timeout_worker_rechecks_queue_after_exit(self):
        result_box: dict[str, Any] = {"status": "ok", "from": "worker"}

        class _RaceExit:
            def __init__(self, target):
                self._target = target
                self._done = False

            def join(self, timeout=None):
                return None

            def is_alive(self):
                if not self._done:
                    self._done = True
                    # Populate the queue right before reporting exit, modeling a worker
                    # that finishes between the deadline check and is_alive().
                    self._target()
                return False

        registry = ToolRegistry(services={})

        def fake_run_in_background(target, name=None, dedicated=False):
            del name, dedicated
            return _RaceExit(target)

        import itertools
        from types import SimpleNamespace

        fake_time = SimpleNamespace(monotonic=MagicMock(side_effect=itertools.chain([0.0], itertools.repeat(2.0))))
        with (
            patch("plugin.framework.tool.run_in_background", side_effect=fake_run_in_background),
            patch("plugin.framework.tool.time", fake_time),
        ):
            result = registry._execute_with_timeout(lambda: result_box, timeout=1.0, tool_name="race_exit")

        assert result == result_box


class TestToolRegistryMainThreadMarshal:
    """Sync tools invoked via ToolRegistry.execute run on the logical main thread."""

    def test_sync_tool_marshaled_from_background(self, uno_thread_safety) -> None:
        skip_if_release_build("release bundles stub thread_guard")
        threads_seen: list = []

        class DummySync(ToolBase):
            name = "dummy_sync"
            description = "x"
            parameters = {"type": "object", "properties": {}}
            uno_services = None
            doc_types = None

            def execute(self, ctx, **kwargs):
                threads_seen.append(threading.current_thread())
                return {"status": "ok"}

        reg = ToolRegistry(MagicMock())
        reg.register(DummySync())
        ctx = ToolContext(MagicMock(), MagicMock(), "writer", {}, "test")

        worker = threading.Thread(target=lambda: reg.execute("dummy_sync", ctx), name="registry-bg")
        worker.start()
        worker.join(timeout=3.0)

        assert len(threads_seen) == 1
        assert threads_seen[0] is uno_thread_safety.pump.main_thread

    def test_async_tool_stays_on_caller_thread(self, uno_thread_safety) -> None:
        threads_seen: list = []
        caller_threads: list = []

        class DummyAsync(ToolBase):
            name = "dummy_async"
            description = "x"
            parameters = {"type": "object", "properties": {}}
            uno_services = None
            doc_types = None

            def is_async(self) -> bool:
                return True

            def execute(self, ctx, **kwargs):
                threads_seen.append(threading.current_thread())
                return {"status": "ok"}

        reg = ToolRegistry(MagicMock())
        reg.register(DummyAsync())
        ctx = ToolContext(MagicMock(), MagicMock(), "writer", {}, "test")

        def bg():
            caller_threads.append(threading.current_thread())
            reg.execute("dummy_async", ctx)

        worker = threading.Thread(target=bg, name="registry-async-bg")
        worker.start()
        worker.join(timeout=3.0)

        assert len(threads_seen) == 1
        assert threads_seen[0] is caller_threads[0]
        assert threads_seen[0] is not uno_thread_safety.pump.main_thread


def test_tool_supports_document_uses_cached_services():
    from plugin.framework.tool import ToolBase, tool_supports_document

    class WriterOnly(ToolBase):
        name = "writer_only"
        description = "x"
        parameters = {"type": "object", "properties": {}}
        uno_services = ["com.sun.star.text.TextDocument"]

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    tool = WriterOnly()
    services = frozenset({"com.sun.star.text.TextDocument"})
    assert tool_supports_document(tool, doc_type="writer", uno_services_supported=services) is True
    assert tool_supports_document(tool, doc_type="calc", uno_services_supported=frozenset({"com.sun.star.sheet.SpreadsheetDocument"})) is False


def test_tool_supports_document_unrestricted_and_doc_types():
    from plugin.framework.tool import ToolBase, tool_supports_document

    class Open(ToolBase):
        name = "open"
        description = "x"
        parameters = {"type": "object", "properties": {}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    class WriterLabel(ToolBase):
        name = "writer_label"
        description = "x"
        parameters = {"type": "object", "properties": {}}
        doc_types = ["writer"]

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    class WriterServicesAndLabel(ToolBase):
        name = "both"
        description = "x"
        parameters = {"type": "object", "properties": {}}
        uno_services = ["com.sun.star.text.TextDocument"]
        doc_types = ["writer"]

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    open_tool = Open()
    assert tool_supports_document(open_tool, doc_type="calc", uno_services_supported=None) is True
    label_only = WriterLabel()
    assert tool_supports_document(label_only, doc_type="writer", uno_services_supported=None) is True
    assert tool_supports_document(label_only, doc_type="calc", uno_services_supported=None) is False
    both = WriterServicesAndLabel()
    calc_svcs = frozenset({"com.sun.star.sheet.SpreadsheetDocument"})
    assert tool_supports_document(both, doc_type="writer", uno_services_supported=calc_svcs) is True


def test_execute_async_delegate_skips_uno_doc_probe(monkeypatch):
    from plugin.framework.thread_guard import guard_uno
    from plugin.doc.specialized_base import DelegateToSubagent

    class _NoExecuteDelegate(DelegateToSubagent):
        def execute(self, ctx, **kwargs):
            return {"status": "ok", "message": "stub"}

    reg = ToolRegistry(MagicMock())
    reg.register(_NoExecuteDelegate())

    mock_doc = MagicMock()
    guarded_doc = guard_uno(mock_doc)
    ctx = ToolContext(
        guarded_doc,
        MagicMock(),
        "writer",
        {},
        "test",
        uno_services_supported=frozenset({"com.sun.star.text.TextDocument"}),
    )
    errors: list[Exception] = []

    def bg():
        try:
            reg.execute("delegate_to_subagent", ctx, domain="document_research", task="find notes")
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=bg, name="delegate-compat-bg")
    worker.start()
    worker.join(timeout=3.0)
    assert not errors
    mock_doc.supportsService.assert_not_called()


def test_get_tools_off_main_thread_without_doc_probe():
    doc = MagicMock()
    doc.supportsService.return_value = True

    class WriterOnly(ToolBase):
        name = "writer_only2"
        description = "x"
        parameters = {"type": "object", "properties": {}}
        uno_services = ["com.sun.star.text.TextDocument"]

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    reg = ToolRegistry(MagicMock())
    reg.register(WriterOnly())
    tools = reg.get_tools(
        doc_type="writer",
        uno_services_supported=frozenset({"com.sun.star.text.TextDocument"}),
    )
    assert any(t.name == "writer_only2" for t in tools)
    doc.supportsService.assert_not_called()


def test_get_tools_names_empty_and_bare_string():
    """None is no filter. [] and "" match nothing. A string is one exact name."""

    class GetTool(ToolBase):
        name = "get"
        description = "x"
        parameters = {"type": "object", "properties": {}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    class TargetTool(ToolBase):
        name = "target"
        description = "x"
        parameters = {"type": "object", "properties": {}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    reg = ToolRegistry(MagicMock())
    reg.register(GetTool())
    reg.register(TargetTool())
    listed = {"filter_doc_type": False}
    assert {t.name for t in reg.get_tools(**listed)} == {"get", "target"}
    assert {t.name for t in reg.get_tools(names=None, **listed)} == {"get", "target"}
    assert reg.get_tools(names=frozenset(), **listed) == []
    assert [t.name for t in reg.get_tools(names=frozenset({"target"}), **listed)] == ["target"]
    assert [t.name for t in reg.get_tools(names=frozenset({"get"}), **listed)] == ["get"]


def test_execute_bypass_thread_guard_allows_background_thread() -> None:
    """Regression: DSPy eval (tools_lo) may call tools from the LO worker thread."""
    calls: list[str] = []

    class DummyTool:
        name = "dummy_sync"
        description = "x"
        parameters = {"type": "object", "properties": {}}
        uno_services = None
        doc_types = None
        fills_schema_defaults = True
        timeout = None

        def get_parameters(self, doc_type=None):
            return self.parameters

        def get_description(self, doc_type=None):
            return self.description

        def validate(self, arguments, *, doc_type=None, caller=None):
            return True, None

        def detects_mutation(self, arguments=None):
            return False

        def is_async(self):
            return False

        def execute(self, ctx, **kwargs):
            calls.append("execute")
            return {"status": "ok"}

        def execute_safe(self, ctx, **kwargs):
            calls.append("execute_safe")
            return {"status": "ok"}

    reg = ToolRegistry(MagicMock())
    reg.register(DummyTool())  # type: ignore[arg-type]
    ctx = ToolContext(MagicMock(), MagicMock(), "writer", {}, "test")

    out: dict | None = None

    def bg():
        nonlocal out
        out = reg.execute_unguarded("dummy_sync", ctx)

    t = threading.Thread(target=bg)
    t.start()
    t.join()

    assert out == {"status": "ok"}
    assert calls == ["execute"]


def _guard_probe_registry():
    """Sync tool whose execute/execute_safe record which runner ran."""
    calls: list[str] = []
    seen: list[dict] = []

    class DummyTool:
        name = "dummy_sync"
        description = "x"
        parameters = {"type": "object", "properties": {"note": {"type": "string"}}}
        uno_services = None
        doc_types = None
        fills_schema_defaults = True
        timeout = None

        def get_parameters(self, doc_type=None):
            return self.parameters

        def get_description(self, doc_type=None):
            return self.description

        def validate(self, arguments, *, doc_type=None, caller=None):
            return True, None

        def detects_mutation(self, arguments=None):
            return False

        def is_async(self):
            return False

        def execute(self, ctx, **kwargs):
            calls.append("execute")
            seen.append(dict(kwargs))
            return {"status": "ok", "note": kwargs.get("note")}

        def execute_safe(self, ctx, **kwargs):
            calls.append("execute_safe")
            seen.append(dict(kwargs))
            return {"status": "ok", "note": kwargs.get("note")}

    reg = ToolRegistry(MagicMock())
    reg.register(DummyTool())  # type: ignore[arg-type]
    ctx = ToolContext(MagicMock(), MagicMock(), "writer", {}, "test")
    return reg, ctx, calls, seen


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        pytest.param({"note": "keep"}, {"status": "ok", "note": "keep"}, id="plain_params"),
        pytest.param(
            {"bypass_thread_guard": False, "note": "keep"},
            {"status": "ok", "note": "keep", "ignored_parameters": ["bypass_thread_guard"]},
            id="bypass_false_in_dict",
        ),
    ],
)
def test_execute_unguarded_skips_guard(params: dict[str, Any], expected: dict[str, Any]) -> None:
    """execute_unguarded must still bypass."""
    reg, ctx, calls, seen = _guard_probe_registry()
    marshalled: list[str] = []

    def fake_marshal(fn):
        marshalled.append("marshal")
        return fn()

    with patch("plugin.framework.tool.main.call", side_effect=fake_marshal):
        # Same shape as tools_lo: keyword, then **params.
        out = reg.execute_unguarded("dummy_sync", ctx, **params)

    assert out == expected
    assert calls == ["execute"]
    assert seen == [{"note": "keep"}]
    assert marshalled == []


@pytest.mark.parametrize(
    ("bypass", "on_bg_thread"),
    [
        pytest.param(True, True, id="bg_true"),
        pytest.param(1, True, id="bg_1"),
        pytest.param("yes", True, id="bg_yes"),
        pytest.param(True, False, id="inline"),
    ],
)
def test_execute_json_spread_cannot_bypass_thread_guard(bypass: object, on_bg_thread: bool) -> None:
    """A **dict must not skip execute_safe, even when the value is truthy.

    If ``bypass_thread_guard`` binds from JSON before ``without_unknown_kwargs``,
    a truthy model value skips ``execute_safe`` and the sync tool runs on the
    worker thread.
    """
    reg, ctx, calls, seen = _guard_probe_registry()
    marshalled: list[str] = []
    box: dict[str, Any] = {}
    worker_exc: list[BaseException] = []
    args = {"bypass_thread_guard": bypass, "note": "keep"}

    def fake_marshal(fn):
        marshalled.append("marshal")
        return fn()

    def run_call() -> None:
        try:
            box["out"] = reg.execute("dummy_sync", ctx, **args)
        except BaseException as exc:
            worker_exc.append(exc)

    with patch("plugin.framework.tool.main.call", side_effect=fake_marshal):
        if on_bg_thread:
            worker = threading.Thread(target=run_call, name="tool-sync-probe")
            worker.start()
            worker.join()
            if worker_exc:
                raise worker_exc[0]
        else:
            run_call()

    assert marshalled == ["marshal"]
    assert calls == ["execute_safe"]
    assert seen == [{"note": "keep"}]
    assert box["out"] == {"status": "ok", "note": "keep"}

def test_tool_get_parameters_value_error_returns_registry_error() -> None:
    class FailingTool(ToolBase):
        name = "failing_tool"
        description = "This tool raises ValueError in get_parameters"

        def get_parameters(self, doc_type: str | None = None) -> dict:
            raise ValueError("Intentional crash")

        def execute(self, ctx, **kwargs) -> dict:
            return {"status": "ok"}

    reg = _make_registry(FailingTool())
    ctx = _make_ctx("writer")
    result = reg.execute("failing_tool", ctx)

    assert result["status"] == "error"
    assert result.get("code") == "TOOL_REGISTRY_ERROR"
    assert result["details"]["original_error"] == "Intentional crash"
    assert result["details"]["error_type"] == "ValueError"
    assert "Intentional crash" in str(result)


def test_execute_spread_colliding_names_handled() -> None:
    reg, ctx, calls, seen = _guard_probe_registry()
    with patch("plugin.framework.tool.main.call", side_effect=lambda fn: fn()):
        out = reg.execute(
            "dummy_sync",
            ctx,
            **{"ctx": 1, "tool_name": "nope", "timeout": 1, "run_threaded": False, "note": "keep"}
        )
    assert out.get("status") == "ok"
    assert out.get("note") == "keep"
    assert seen == [{"note": "keep"}]
    assert sorted(out.get("ignored_parameters", [])) == ["ctx", "run_threaded", "timeout", "tool_name"]


def test_execute_tool_with_timeout_tool_name_run_threaded_in_schema() -> None:
    seen: list[dict] = []

    class AdvancedParamsTool(ToolBase):
        name = "advanced_params"
        description = "has timeout and tool_name in schema"
        parameters = {
            "type": "object",
            "properties": {
                "timeout": {"type": "integer"},
                "tool_name": {"type": "string"},
                "run_threaded": {"type": "boolean"},
            },
        }

        def execute(self, ctx, **kwargs):
            seen.append(dict(kwargs))
            return {"status": "ok", "kwargs": kwargs}

    reg = ToolRegistry(MagicMock())
    reg.register(AdvancedParamsTool())
    ctx = ToolContext(MagicMock(), MagicMock(), "writer", {}, "test")
    with patch("plugin.framework.tool.main.call", side_effect=lambda fn: fn()):
        out = reg.execute("advanced_params", ctx, timeout=5, tool_name="my_name", run_threaded=True)

    assert out.get("status") == "ok"
    assert seen == [{"timeout": 5, "tool_name": "my_name", "run_threaded": True}]


def test_sync_tool_timeout_none_returns_ok() -> None:
    class NoneTimeoutTool(ToolBase):
        name = "none_timeout_tool"
        description = "Tool with timeout = None"
        timeout = None
        parameters = {"type": "object", "properties": {}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok", "result": 42}

    reg = ToolRegistry(MagicMock())
    reg.register(NoneTimeoutTool())
    ctx = ToolContext(MagicMock(), MagicMock(), "writer", {}, "test")
    with patch("plugin.framework.tool.main.call", side_effect=lambda fn: fn()):
        out = reg.execute("none_timeout_tool", ctx)
    assert out.get("status") == "ok"
    assert out.get("result") == 42


def test_doc_type_probe_on_main_only() -> None:
    reg = ToolRegistry(MagicMock())
    doc = MagicMock()

    with patch.object(main, "is_current", return_value=True), \
         patch("plugin.framework.doc_type.doc_type_str_from_doc", return_value="writer") as mock_probe:
        reg.get_schemas(doc=doc)
        assert mock_probe.call_count == 1

    with patch.object(main, "is_current", return_value=True), \
         patch("plugin.framework.doc_type.doc_type_str_from_doc", return_value="writer") as mock_probe:
        reg.get_schemas(doc=doc, doc_type="writer")
        mock_probe.assert_not_called()

    with patch.object(main, "is_current", return_value=False), \
         patch("plugin.framework.doc_type.doc_type_str_from_doc", return_value="writer") as mock_probe:
        reg.get_tools(doc=doc)
        mock_probe.assert_not_called()
        reg.get_schemas(doc=doc)
        mock_probe.assert_not_called()


def test_get_schemas_unknown_protocol_does_not_probe() -> None:
    reg = ToolRegistry(MagicMock())
    doc = MagicMock()

    with patch.object(main, "is_current", return_value=True), \
         patch("plugin.framework.doc_type.doc_type_str_from_doc", return_value="writer") as mock_probe, \
         patch("plugin.framework.tool.ToolRegistry.get_tools") as mock_get_tools:
        with pytest.raises(ValueError, match="Unknown protocol: xml"):
            reg.get_schemas("xml", doc=doc)
        mock_probe.assert_not_called()
        mock_get_tools.assert_not_called()


def test_specialized_domain_flag() -> None:
    from plugin.writer.specialized_base import ToolWriterSpecialBase

    class PlainBaseTool(ToolBase):
        name = "plain_tables"
        description = "plain tables tool"
        specialized_domain = "tables"
        parameters = {"type": "object", "properties": {}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    class WriterSpecialTool(ToolWriterSpecialBase):
        name = "writer_tables"
        description = "writer tables tool"
        specialized_domain = "tables"
        parameters = {"type": "object", "properties": {}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    class CrossCuttingTool(ToolBase):
        name = "cross_tables"
        description = "cross-cutting tables tool"
        specialized_domain = "tables"
        specialized_cross_cutting = True
        parameters = {"type": "object", "properties": {}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    reg = ToolRegistry(MagicMock())
    plain = PlainBaseTool()
    writer = WriterSpecialTool()
    cross = CrossCuttingTool()
    reg.register(plain)
    reg.register(writer)
    reg.register(cross)

    tools = reg.get_tools(active_domain="tables", filter_doc_type=False, exclude_tiers=())
    tool_names = [t.name for t in tools]
    assert "plain_tables" not in tool_names
    assert "writer_tables" in tool_names
    assert "cross_tables" in tool_names


def test_get_tools_signature_and_ctx() -> None:
    reg = ToolRegistry(MagicMock())
    sentinel_ctx = object()
    seen: list[Any] = []

    def _track(tools: list[Any], ctx: Any = None) -> list[Any]:
        seen.append(ctx)
        return tools

    reg.tool_filters = [_track]
    reg.get_tools(ctx=sentinel_ctx)
    assert seen == [sentinel_ctx]


def test_prepare_tool_call_coerces_before_validate() -> None:
    from types import SimpleNamespace
    from plugin.framework.tool import ToolBase, prepare_tool_call

    class _CoerceTool(ToolBase):
        name = "coerce_probe"
        description = "Probe tool."
        parameters = {
            "type": "object",
            "properties": {
                "page": {"type": "integer"},
                "flag": {"type": "boolean"},
                "op": {"type": "string", "enum": ["GREATER", "LESS"]},
            },
            "required": ["page", "flag", "op"],
        }

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    prepared = prepare_tool_call(
        _CoerceTool(),
        SimpleNamespace(doc_type="writer", caller=None),
        "coerce_probe",
        {"page": "2", "flag": "true", "op": "greater"},
    )
    assert prepared.error is None
    assert prepared.kwargs == {"page": 2, "flag": True, "op": "GREATER"}
    assert type(prepared.kwargs["page"]) is int
    assert prepared.kwargs["flag"] is True


def test_prepare_tool_call_ambiguous_enum_lists_options() -> None:
    from types import SimpleNamespace
    from plugin.framework.tool import ToolBase, prepare_tool_call

    class _EnumTool(ToolBase):
        name = "enum_probe"
        description = "Probe tool."
        parameters = {
            "type": "object",
            "properties": {"op": {"type": "string", "enum": ["alpha1", "alpha2"]}},
            "required": ["op"],
        }

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    prepared = prepare_tool_call(
        _EnumTool(),
        SimpleNamespace(doc_type="writer", caller=None),
        "enum_probe",
        {"op": "alpha3"},
    )
    assert prepared.error is not None
    assert prepared.error["code"] == "VALIDATION_ERROR"
    assert "Valid options" in prepared.error["message"]


def test_prepare_tool_call_rejects_lone_surrogates() -> None:
    import json
    from types import SimpleNamespace
    from plugin.framework.tool import ToolBase, prepare_tool_call

    class _TextTool(ToolBase):
        name = "text_probe"
        description = "Probe tool."
        parameters = {
            "type": "object",
            "properties": {
                "content": {"type": ["string", "array"], "items": {"type": "string"}},
                "items": {"type": "array", "items": {"type": "string"}},
                "meta": {"type": "object"},
            },
        }

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    tool = _TextTool()
    ctx = SimpleNamespace(doc_type="writer", caller="chat")

    # Top-level lone high surrogate (as returned by json.loads for a cut-off emoji escape).
    bad_text = json.loads('"Hello \\ud83d world"')
    prepared = prepare_tool_call(tool, ctx, "text_probe", {"content": bad_text})
    assert prepared.error is not None
    assert prepared.error["code"] == "VALIDATION_ERROR"
    assert "content" in prepared.error["message"]
    assert "U+D83D" in prepared.error["message"]
    assert "\ufffd" not in prepared.error["message"]
    json.dumps(prepared.error, ensure_ascii=False).encode("utf-8")

    # Nested list item carrying a surrogateescape-style low surrogate.
    prepared_list = prepare_tool_call(tool, ctx, "text_probe", {"content": ["ok", "bad \udc80"]})
    assert prepared_list.error is not None
    assert prepared_list.error["code"] == "VALIDATION_ERROR"
    assert "content[1]" in prepared_list.error["message"]
    assert "U+DC80" in prepared_list.error["message"]

    # Adjacent surrogate code points in Python str (still invalid UTF-8 / crashes PyUNO).
    prepared_pair = prepare_tool_call(tool, ctx, "text_probe", {"content": chr(0xD83D) + chr(0xDE00)})
    assert prepared_pair.error is not None
    assert prepared_pair.error["code"] == "VALIDATION_ERROR"

    # JSON-stringified array decoded during coerce_call_args.
    prepared_coerced = prepare_tool_call(tool, ctx, "text_probe", {"items": '["ok", "\\ud83d"]'})
    assert prepared_coerced.error is not None
    assert prepared_coerced.error["code"] == "VALIDATION_ERROR"
    assert "items[1]" in prepared_coerced.error["message"]

    # Dict key containing a lone surrogate must not leak into the UTF-8 error payload.
    prepared_key = prepare_tool_call(tool, ctx, "text_probe", {"meta": {"\ud83d": "v"}})
    assert prepared_key.error is not None
    assert prepared_key.error["code"] == "VALIDATION_ERROR"
    json.dumps(prepared_key.error, ensure_ascii=False).encode("utf-8")

    # Dropped unknown parameter values never reach UNO and do not fail the call.
    ok_ignored = prepare_tool_call(tool, ctx, "text_probe", {"content": "ok", "stray": "\ud83d"})
    assert ok_ignored.error is None
    assert ok_ignored.ignored == ["stray"]

    # Deeply nested structures are scanned iteratively without RecursionError.
    deep: object = "\ud83d"
    for _depth in range(1500):
        deep = [deep]
    prepared_deep = prepare_tool_call(tool, ctx, "text_probe", {"meta": {"nested": deep}})
    assert prepared_deep.error is not None
    assert prepared_deep.error["code"] == "VALIDATION_ERROR"
    assert "U+D83D" in prepared_deep.error["message"]

    # Valid supplementary characters pass through untouched.
    ok_prepared = prepare_tool_call(tool, ctx, "text_probe", {"content": "A\U0001f600B \U0002000b"})
    assert ok_prepared.error is None
    assert ok_prepared.kwargs["content"] == "A\U0001f600B \U0002000b"


def test_tool_registry_execute_blocks_lone_surrogate_before_execute() -> None:
    from plugin.framework.tool import ToolBase, ToolContext, ToolRegistry

    called = False

    class _SentinelTool(ToolBase):
        name = "surrogate_sentinel"
        description = "Must not run when arguments hold a lone surrogate."
        parameters = {
            "type": "object",
            "properties": {"content": {"type": "string"}},
            "required": ["content"],
        }

        def execute(self, ctx, **kwargs):
            nonlocal called
            called = True
            return {"status": "ok"}

    reg = ToolRegistry(services=None)
    reg.register(_SentinelTool())
    ctx = ToolContext(doc=None, ctx=None, doc_type="writer", services=None, caller="chat")

    res = reg.execute("surrogate_sentinel", ctx, content="Hello \ud83d world")
    assert res["status"] == "error"
    assert res["code"] == "VALIDATION_ERROR"
    assert "U+D83D" in res["message"]
    assert called is False


def test_tool_registry_execute_read_only_target_passes_arguments_to_detects_mutation() -> None:
    from plugin.framework.tool import ToolBase, ToolContext, ToolRegistry

    class _ArgAwareTool(ToolBase):
        name = "arg_aware_tool"
        description = "Read-only when mode='read'."
        parameters = {
            "type": "object",
            "properties": {"mode": {"type": "string"}},
            "required": ["mode"],
        }

        def detects_mutation(self, arguments=None) -> bool:
            return not (isinstance(arguments, dict) and arguments.get("mode") == "read")

        def execute(self, ctx, **kwargs):
            return {"status": "ok", "mode": kwargs["mode"]}

    reg = ToolRegistry(services=None)
    reg.register(_ArgAwareTool())
    ctx = ToolContext(doc=None, ctx=None, doc_type="writer", services=None, caller="chat", read_only_target=True)

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        ok_res = reg.execute("arg_aware_tool", ctx, mode="read")
        blocked_res = reg.execute("arg_aware_tool", ctx, mode="write")

    assert ok_res == {"status": "ok", "mode": "read"}
    assert blocked_res["status"] == "error"
    assert blocked_res["code"] == "READ_ONLY_TARGET"


@pytest.mark.parametrize(
    ("kind", "expected_code"),
    [("disposed", "DOCUMENT_DISPOSED"), ("thread", "TOOL_REGISTRY_ERROR")],
)
def test_tool_registry_execute_converts_listener_boundary_to_tool_error(kind: str, expected_code: str) -> None:
    from plugin.framework.tool import ToolBase, ToolContext, ToolRegistry
    from plugin.framework.uno_listeners import ListenerBoundary

    class _BoundaryTool(ToolBase):
        name = "boundary_tool"
        description = "Raises ListenerBoundary."
        parameters = {"type": "object", "properties": {}}
        requires_document = False

        def execute(self, ctx, **kwargs):
            raise ListenerBoundary(kind, RuntimeError(f"boundary {kind}"))

    reg = ToolRegistry(services=None)
    reg.register(_BoundaryTool())
    ctx = ToolContext(doc=None, ctx=None, doc_type="writer", services=None, caller="mcp")

    with patch("plugin.framework.tool.main.call", side_effect=lambda fn: fn()):
        res = reg.execute("boundary_tool", ctx)

    assert res["status"] == "error"
    assert res["code"] == expected_code
    assert res["details"]["error_type"] == "ListenerBoundary"
    assert res["details"]["original_error"] == f"boundary {kind}"
