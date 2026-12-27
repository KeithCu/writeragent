import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from com.sun.star.task import PasswordRequest

from plugin.doc.document_file_tools import (
    DocumentExport,
    DocumentOpen,
    DocumentSave,
    _AbortPrompts,
    _save_failure,
    export_filter,
)
from plugin.doc.document_research import resolve_file_target
from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE, DocumentType
from plugin.framework.tool import ToolRegistry
from plugin.framework.url_utils import path_from_file_url
from plugin.tests.testing_utils import mark_calc


def _make_model(url: str = "file:///tmp/test.odt", uid: str = "uid-1", *, modified: bool = False, read_only: bool = False):
    model = MagicMock()
    model.getURL.return_value = url
    model.hasLocation.return_value = bool(url)
    model.isModified.return_value = modified
    model.isReadonly.return_value = read_only
    model.RuntimeUID = uid
    return model


def _make_ctx(doc=None):
    ctx = MagicMock()
    ctx.ctx = MagicMock()
    ctx.doc = doc
    return ctx


def test_document_file_tools_registry_filtering():
    registry = ToolRegistry(MagicMock())
    open_tool = DocumentOpen()
    save_tool = DocumentSave()
    export_tool = DocumentExport()
    for tool in (open_tool, save_tool, export_tool):
        registry.register(tool)

    default_tools = registry.get_tools()
    assert open_tool not in default_tools
    assert save_tool not in default_tools
    assert export_tool not in default_tools

    mcp_tools = registry.get_tools(exclude_tiers=frozenset({"specialized", "specialized_control"}))
    assert open_tool in mcp_tools
    assert save_tool in mcp_tools
    assert export_tool in mcp_tools

    assert export_tool.requires_document_lock() is True


def test_export_filter():
    assert export_filter("writer", "/x/Modèle.DOCX", save=True) == "MS Word 2007 XML"
    assert export_filter("calc", "/x/a.pdf", save=False) == "calc_pdf_Export"

    err_pdf = export_filter("writer", "/x/a.pdf", save=True)
    assert isinstance(err_pdf, tuple)
    assert err_pdf[0] == "EXPORT_ONLY_FORMAT" and "document_export" in err_pdf[1]

    err_xyz = export_filter("writer", "/x/a.xyz", save=False)
    assert isinstance(err_xyz, tuple)
    assert err_xyz[0] == "UNKNOWN_FORMAT" and ".odt" in err_xyz[1] and ".docx" in err_xyz[1]

    err_unknown = export_filter("unknown", "/x/a.odt", save=True)
    assert isinstance(err_unknown, tuple)
    assert err_unknown[0] == "UNSUPPORTED_DOCUMENT"

    assert export_filter("impress", "/x/a.pptx", save=True) == "Impress MS PowerPoint 2007 XML"
    draw_err = export_filter("draw", "/x/a.pptx", save=True)
    assert isinstance(draw_err, tuple)
    assert draw_err[0] == "UNKNOWN_FORMAT"


def test_resolve_file_target(tmp_path):
    assert resolve_file_target("relative/doc.odt") is None
    assert resolve_file_target("http://example.com/doc.odt") is None

    target = tmp_path / "wa probe" / "Modèle é.odt"
    resolved = resolve_file_target(str(target))
    assert resolved is not None
    path, url = resolved
    assert path == str(target)
    assert url == target.as_uri()
    assert url.startswith("file:///")
    assert "%20" in url
    assert "%C3%A9" in url

    rooted = resolve_file_target("/wa-rooted/x.odt")
    assert rooted is not None
    assert rooted[0] == os.path.normpath(os.path.abspath("/wa-rooted/x.odt"))

    url_target = tmp_path / "from url.odt"
    assert resolve_file_target(url_target.as_uri()) == (
        str(url_target),
        url_target.as_uri(),
    )

    # Matching quotes (and inner spaces) are stripped; mismatched or empty quotes are not paths.
    assert resolve_file_target(f'"{target}"') == (str(target), target.as_uri())
    assert resolve_file_target(f"'{target}'") == (str(target), target.as_uri())
    assert resolve_file_target(f'"{url_target.as_uri()}"') == (str(url_target), url_target.as_uri())
    assert resolve_file_target(f'  " {target} "  ') == (str(target), target.as_uri())
    assert resolve_file_target(f'"{target}\'') is None
    assert resolve_file_target('"') is None
    assert resolve_file_target('""') is None
    inner_quote = tmp_path / 'a"b.odt'
    assert resolve_file_target(str(inner_quote)) == (str(inner_quote), inner_quote.as_uri())


def test_document_open_missing_file(tmp_path):
    missing = tmp_path / "missing.odt"
    with patch("plugin.doc.document_file_tools.get_desktop") as mock_desktop:
        res = DocumentOpen().execute(_make_ctx(), path=str(missing))
    assert res["status"] == "error"
    assert res["code"] == "FILE_NOT_FOUND"
    mock_desktop.assert_not_called()


def test_document_open_fresh_file(tmp_path):
    target = tmp_path / "hello.odt"
    target.write_text("x", encoding="utf-8")
    model = _make_model(url=target.as_uri(), uid="uid-new")
    desktop = MagicMock()
    desktop.loadComponentFromURL.return_value = model

    with patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(None, None)), \
         patch("plugin.doc.document_file_tools._detect_load_filter", return_value=("writer8", TEXT_DOCUMENT_SERVICE)), \
         patch("plugin.doc.document_file_tools.get_desktop", return_value=desktop), \
         patch("plugin.doc.document_research.system_path_from_url", return_value=str(target)):
        res = DocumentOpen().execute(_make_ctx(), path=str(target))

    assert res["status"] == "ok"
    assert res["already_open"] is False
    assert res["document"]["uid"] == "uid-new"
    assert desktop.loadComponentFromURL.call_args.args == (target.as_uri(), "_default", 0, ())


def test_document_open_quoted_path(tmp_path):
    target = tmp_path / "quoted doc.odt"
    target.write_text("x", encoding="utf-8")
    model = _make_model(url=target.as_uri(), uid="uid-quoted")
    desktop = MagicMock()
    desktop.loadComponentFromURL.return_value = model

    with patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(None, None)), \
         patch("plugin.doc.document_file_tools._detect_load_filter", return_value=("writer8", TEXT_DOCUMENT_SERVICE)), \
         patch("plugin.doc.document_file_tools.get_desktop", return_value=desktop), \
         patch("plugin.doc.document_research.system_path_from_url", return_value=str(target)):
        res = DocumentOpen().execute(_make_ctx(), path=f'"{target}"')

    assert res["status"] == "ok"
    assert desktop.loadComponentFromURL.call_args.args == (target.as_uri(), "_default", 0, ())


def test_document_open_as_template(tmp_path):
    target = tmp_path / "tpl.ott"
    target.write_text("x", encoding="utf-8")
    model = _make_model(url="", uid="uid-tpl")
    desktop = MagicMock()
    desktop.loadComponentFromURL.return_value = model
    prop = SimpleNamespace(Name="AsTemplate", Value=True)

    with patch("plugin.doc.document_file_tools.resolve_document_by_url") as mock_resolve, \
         patch("plugin.doc.document_file_tools._detect_load_filter", return_value=("writer8", TEXT_DOCUMENT_SERVICE)), \
         patch("plugin.doc.document_file_tools.get_desktop", return_value=desktop), \
         patch("plugin.doc.document_file_tools.create_property_value", return_value=prop) as mock_cpv, \
         patch("plugin.doc.document_research.get_document_type", return_value=DocumentType.WRITER):
        res = DocumentOpen().execute(_make_ctx(), path=str(target), as_template=True)

    mock_resolve.assert_not_called()
    mock_cpv.assert_called_once_with("AsTemplate", True)
    props_arg = desktop.loadComponentFromURL.call_args.args[3]
    assert len(props_arg) == 1 and props_arg[0].Name == "AsTemplate"
    assert res["status"] == "ok"
    assert res["already_open"] is False


def test_document_open_already_open(tmp_path):
    target = tmp_path / "open.odt"
    target.write_text("x", encoding="utf-8")
    existing = _make_model(url=target.as_uri(), uid="uid-open")

    with patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(existing, "writer")), \
         patch("plugin.doc.document_file_tools.get_desktop") as mock_desktop, \
         patch("plugin.doc.document_research.system_path_from_url", return_value=str(target)):
        res = DocumentOpen().execute(_make_ctx(), path=str(target))

    mock_desktop.assert_not_called()
    assert res["status"] == "ok"
    assert res["already_open"] is True
    assert res["document"]["uid"] == "uid-open"


def test_document_open_load_returns_none(tmp_path):
    target = tmp_path / "bad.odt"
    target.write_text("x", encoding="utf-8")
    desktop = MagicMock()
    desktop.loadComponentFromURL.return_value = None

    with patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(None, None)), \
         patch("plugin.doc.document_file_tools._detect_load_filter", return_value=("writer8", TEXT_DOCUMENT_SERVICE)), \
         patch("plugin.doc.document_file_tools.get_desktop", return_value=desktop):
        res = DocumentOpen().execute(_make_ctx(), path=str(target))

    assert res["status"] == "error"
    assert res["code"] == "OPEN_FAILED"


def test_document_open_refuses_unsupported_type(tmp_path):
    target = tmp_path / "book.odm"
    target.write_text("x", encoding="utf-8")
    desktop = MagicMock()

    with patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(None, None)), \
         patch(
             "plugin.doc.document_file_tools._detect_load_filter",
             return_value=("writerglobal8", "com.sun.star.text.GlobalDocument"),
         ), \
         patch("plugin.doc.document_file_tools.get_desktop", return_value=desktop):
        res = DocumentOpen().execute(_make_ctx(), path=str(target))

    assert res["status"] == "error"
    assert res["code"] == "UNSUPPORTED_DOCUMENT"
    desktop.loadComponentFromURL.assert_not_called()


def test_document_open_already_open_unsupported(tmp_path):
    target = tmp_path / "page.html"
    target.write_text("<html></html>", encoding="utf-8")
    existing = _make_model(url=target.as_uri(), uid="uid-web")
    desktop = MagicMock()

    with patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(existing, "unknown")), \
         patch("plugin.doc.document_file_tools.get_desktop", return_value=desktop):
        res = DocumentOpen().execute(_make_ctx(), path=str(target))

    assert res["status"] == "error"
    assert res["code"] == "UNSUPPORTED_DOCUMENT"
    desktop.loadComponentFromURL.assert_not_called()
    existing.close.assert_not_called()


def test_document_save_in_place_and_errors():
    untitled = _make_model(url="")
    res_untitled = DocumentSave().execute(_make_ctx(untitled))
    assert res_untitled["code"] == "NO_LOCATION"
    untitled.storeSelf.assert_not_called()

    ro_doc = _make_model(read_only=True)
    res_ro = DocumentSave().execute(_make_ctx(ro_doc))
    assert res_ro["code"] == "READ_ONLY"
    ro_doc.storeSelf.assert_not_called()

    saved_doc = _make_model(url="file:///tmp/ok.odt", uid="uid-saved")
    with patch("plugin.doc.document_research.system_path_from_url", return_value="/tmp/ok.odt"):
        res_ok = DocumentSave().execute(_make_ctx(saved_doc))
        res_empty = DocumentSave().execute(_make_ctx(saved_doc), path="")
    assert res_ok["status"] == "ok"
    assert res_empty["status"] == "ok"
    assert saved_doc.storeSelf.call_count == 2


def test_document_save_as_formats(tmp_path):
    doc = _make_model(url="file:///tmp/src.odt", uid="uid-1")
    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.WRITER):
        res_pdf = DocumentSave().execute(_make_ctx(doc), path=str(tmp_path / "out.pdf"))
        assert res_pdf["code"] == "EXPORT_ONLY_FORMAT"

        docx_path = tmp_path / "out.docx"
        with patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(None, None)), \
             patch("plugin.doc.document_file_tools.create_property_value", side_effect=lambda n, v: SimpleNamespace(Name=n, Value=v)), \
             patch("plugin.doc.document_research.system_path_from_url", return_value=str(docx_path)):
            res_docx = DocumentSave().execute(_make_ctx(doc), path=str(docx_path))

    assert res_docx["status"] == "ok"
    assert "warning" not in res_docx
    doc.storeAsURL.assert_called_once()
    call_url, call_props = doc.storeAsURL.call_args.args
    assert call_url == docx_path.as_uri()
    assert next(p.Value for p in call_props if p.Name == "FilterName") == "MS Word 2007 XML"
    assert any(p.Name == "InteractionHandler" for p in call_props)


def test_document_save_lossy_warning(tmp_path):
    doc = _make_model(url="file:///tmp/notes.txt", uid="uid-txt")
    doc.getArgs.return_value = (SimpleNamespace(Name="FilterName", Value="Text"),)
    with patch("plugin.doc.document_research.system_path_from_url", return_value="/tmp/notes.txt"):
        res = DocumentSave().execute(_make_ctx(doc))
    assert res["status"] == "ok"
    assert "warning" in res


def test_document_export(tmp_path):
    doc = _make_model(url="file:///tmp/src.odt", uid="uid-1")
    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.WRITER):
        res_bad = DocumentExport().execute(_make_ctx(doc), path=str(tmp_path / "out.xyz"))
        assert res_bad["code"] == "UNKNOWN_FORMAT"

        pdf_path = tmp_path / "out.pdf"
        with patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(None, None)), \
             patch("plugin.doc.document_file_tools.create_property_value", side_effect=lambda n, v: SimpleNamespace(Name=n, Value=v)), \
             patch("plugin.doc.document_research.system_path_from_url", return_value="/tmp/src.odt"):
            res_pdf = DocumentExport().execute(_make_ctx(doc), path=str(pdf_path))

    assert res_pdf["status"] == "ok"
    assert res_pdf["path"] == str(pdf_path)
    doc.storeToURL.assert_called_once()
    call_url, call_props = doc.storeToURL.call_args.args
    assert call_url == pdf_path.as_uri()
    assert next(p.Value for p in call_props if p.Name == "FilterName") == "writer_pdf_Export"
    assert any(p.Name == "InteractionHandler" for p in call_props)


def test_document_save_and_export_missing_folder(tmp_path):
    doc = _make_model(url="file:///tmp/src.odt", uid="uid-1")
    missing_dir = tmp_path / "does-not-exist"
    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.WRITER):
        res_save = DocumentSave().execute(_make_ctx(doc), path=str(missing_dir / "out.odt"))
        res_export = DocumentExport().execute(_make_ctx(doc), path=str(missing_dir / "out.pdf"))

    assert res_save["status"] == "error"
    assert res_save["code"] == "DIRECTORY_NOT_FOUND"
    assert str(missing_dir) in res_save["message"]
    doc.storeAsURL.assert_not_called()

    assert res_export["status"] == "error"
    assert res_export["code"] == "DIRECTORY_NOT_FOUND"
    assert str(missing_dir) in res_export["message"]
    doc.storeToURL.assert_not_called()


def _make_calc_doc(sheet_names: tuple[str, ...], *, filter_name: str = "calc8"):
    doc = mark_calc(_make_model(url="file:///tmp/book.ods", uid="uid-calc"))
    doc.getArgs.return_value = (SimpleNamespace(Name="FilterName", Value=filter_name),)
    sheets = MagicMock()
    sheets.getCount.return_value = len(sheet_names)
    sheets.getElementNames.return_value = sheet_names
    doc.getSheets.return_value = sheets
    return doc


def test_multisheet_csv_save_refuses_and_export_uses_active_sheet(tmp_path):
    doc = _make_calc_doc(("Summary", "_hidden", "Detail"))
    active_sheet = MagicMock()
    active_sheet.getName.return_value = "Detail"
    active_sheet.getRangeAddress.return_value = SimpleNamespace(Sheet=2)
    doc.getCurrentController.return_value.getActiveSheet.return_value = active_sheet

    recorded_props: list[tuple[str, tuple[Any, ...]]] = []

    def _fake_store_to_url(url: str, props: tuple[Any, ...]) -> None:
        recorded_props.append((url, props))
        local = path_from_file_url(url)
        assert local is not None
        temp_dir = Path(local).parent
        (temp_dir / "sheet-Detail.csv").write_text("col1,col2\n", encoding="utf-8")

    doc.storeToURL.side_effect = _fake_store_to_url

    csv_path = tmp_path / "out.csv"
    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.CALC), \
         patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(None, None)), \
         patch("plugin.doc.document_file_tools.create_property_value", side_effect=lambda n, v: SimpleNamespace(Name=n, Value=v)):
        res_save = DocumentSave().execute(_make_ctx(doc), path=str(csv_path))
        res_export = DocumentExport().execute(_make_ctx(doc), path=str(csv_path))
        res_empty_sheet = DocumentExport().execute(_make_ctx(doc), path=str(csv_path), sheet="  ")

    assert res_save["status"] == "error"
    assert res_save["code"] == "SHEET_REQUIRED"
    assert "3" in res_save["message"]
    assert "Summary" in res_save["message"]
    assert "Detail" in res_save["message"]
    assert "_hidden" not in res_save["message"]
    doc.storeAsURL.assert_not_called()

    assert len(recorded_props) == 2
    for call_url, call_props in recorded_props:
        assert call_url.endswith("/sheet.csv")
        opts = next(p.Value for p in call_props if p.Name == "FilterOptions")
        assert opts.endswith(",3")
    for res in (res_export, res_empty_sheet):
        assert res["status"] == "ok"
        assert res["sheet"] == "Detail"
        assert res["sheet_index"] == 2
        assert res["message"] == f"Exported sheet 'Detail' to {csv_path}."
    assert csv_path.read_text(encoding="utf-8") == "col1,col2\n"


def test_single_sheet_csv_export_without_sheet_uses_store_to_url(tmp_path):
    doc = _make_calc_doc(("Only",))
    only_sheet = MagicMock()
    only_sheet.getName.return_value = "Only"
    only_sheet.getRangeAddress.return_value = SimpleNamespace(Sheet=0)
    doc.getCurrentController.return_value.getActiveSheet.return_value = only_sheet

    csv_path = tmp_path / "single.csv"
    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.CALC), \
         patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(None, None)), \
         patch("plugin.doc.document_file_tools.create_property_value", side_effect=lambda n, v: SimpleNamespace(Name=n, Value=v)):
        res = DocumentExport().execute(_make_ctx(doc), path=str(csv_path))

    assert res["status"] == "ok"
    assert res["sheet"] == "Only"
    assert res["sheet_index"] == 0
    assert res["message"] == f"Exported sheet 'Only' to {csv_path}."
    doc.storeToURL.assert_called_once()
    call_url, call_props = doc.storeToURL.call_args.args
    assert call_url == csv_path.as_uri()
    assert next(p.Value for p in call_props if p.Name == "FilterName") == "Text - txt - csv (StarCalc)"
    assert any(p.Name == "InteractionHandler" for p in call_props)
    assert not any(p.Name == "FilterOptions" for p in call_props)


@pytest.mark.parametrize("filter_name", ["Text - txt - csv (StarCalc)", "DIF"])
def test_inplace_save_single_sheet_format_checks_sheet_count(filter_name):
    doc_multi = _make_calc_doc(("One", "Two"), filter_name=filter_name)
    res_err = DocumentSave().execute(_make_ctx(doc_multi))
    assert res_err["status"] == "error"
    assert res_err["code"] == "SHEET_REQUIRED"
    doc_multi.storeSelf.assert_not_called()

    doc_one = _make_calc_doc(("One",), filter_name=filter_name)
    with patch("plugin.doc.document_research.system_path_from_url", return_value="/tmp/book.ods"):
        res_ok = DocumentSave().execute(_make_ctx(doc_one))
    assert res_ok["status"] == "ok"
    doc_one.storeSelf.assert_called_once()


def test_document_export_sheet_not_supported(tmp_path):
    calc_doc = _make_calc_doc(("One", "Two"))
    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.CALC):
        res_xlsx = DocumentExport().execute(_make_ctx(calc_doc), path=str(tmp_path / "out.xlsx"), sheet="One")
    assert res_xlsx["status"] == "error"
    assert res_xlsx["code"] == "SHEET_NOT_SUPPORTED"

    writer_doc = _make_model(url="file:///tmp/doc.odt", uid="uid-w")
    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.WRITER):
        res_txt = DocumentExport().execute(_make_ctx(writer_doc), path=str(tmp_path / "out.txt"), sheet="One")
    assert res_txt["status"] == "error"
    assert res_txt["code"] == "SHEET_NOT_SUPPORTED"


@pytest.mark.parametrize(("filename", "sheet"), [("open.csv", "One"), ("open.xlsx", None)])
def test_document_export_refuses_open_path(tmp_path, filename, sheet):
    doc = _make_calc_doc(("One", "Two"))
    target_path = tmp_path / filename
    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.CALC), \
         patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(MagicMock(), "calc")):
        kwargs = {"path": str(target_path)}
        if sheet is not None:
            kwargs["sheet"] = sheet
        res = DocumentExport().execute(_make_ctx(doc), **kwargs)

    assert res["status"] == "error"
    assert res["code"] == "PATH_IS_OPEN"
    doc.storeToURL.assert_not_called()


def test_document_export_sheet_missing_output_leaves_existing_file_intact(tmp_path):
    doc = _make_calc_doc(("One", "Two"))
    sheet_obj = MagicMock()
    sheet_obj.getRangeAddress.return_value = SimpleNamespace(Sheet=1)
    doc.getSheets.return_value.hasByName.return_value = True
    doc.getSheets.return_value.getByName.return_value = sheet_obj

    csv_path = tmp_path / "existing.csv"
    csv_path.write_text("keep-me\n", encoding="utf-8")

    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.CALC), \
         patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(None, None)), \
         patch("plugin.doc.document_file_tools.create_property_value", side_effect=lambda n, v: SimpleNamespace(Name=n, Value=v)):
        res = DocumentExport().execute(_make_ctx(doc), path=str(csv_path), sheet="Two")

    assert res["status"] == "error"
    assert res["code"] == "EXPORT_FAILED"
    assert csv_path.read_text(encoding="utf-8") == "keep-me\n"


def test_document_save_refuses_path_of_another_open_document(tmp_path):
    doc = _make_model(url="file:///tmp/src.odt", uid="uid-1")
    other = _make_model(url=(tmp_path / "other.odt").as_uri(), uid="uid-2")
    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.WRITER), \
         patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(other, "writer")):
        res = DocumentSave().execute(_make_ctx(doc), path=str(tmp_path / "other.odt"))

    assert res["status"] == "error"
    assert res["code"] == "PATH_IS_OPEN"
    doc.storeSelf.assert_not_called()
    doc.storeAsURL.assert_not_called()


def test_document_save_own_path_saves_in_place(tmp_path):
    own_path = tmp_path / "own.odt"
    doc = _make_model(url=own_path.as_uri(), uid="uid-own")
    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.WRITER), \
         patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(doc, "writer")), \
         patch("plugin.doc.document_research.system_path_from_url", return_value=str(own_path)):
        res = DocumentSave().execute(_make_ctx(doc), path=str(own_path))

    assert res["status"] == "ok"
    doc.storeSelf.assert_called_once()
    doc.storeAsURL.assert_not_called()


def test_save_failure_explains_refused_prompt(tmp_path):
    from com.sun.star.document import ChangedByOthersRequest, LockedOnSavingRequest, OwnLockOnDocumentRequest

    prompts = _AbortPrompts()
    prompts.request = ChangedByOthersRequest()
    err_changed = _save_failure(prompts, RuntimeError("boom"), "/tmp/a.odt", "SAVE_FAILED")
    assert err_changed.code == "FILE_CHANGED_ON_DISK"
    assert "/tmp/a.odt" in err_changed.message

    locked_req = LockedOnSavingRequest()
    locked_req.UserInfo = "Alice"  # type: ignore[attr-defined]
    prompts.request = locked_req
    err_locked = _save_failure(prompts, RuntimeError("boom"), "/tmp/a.odt", "EXPORT_FAILED")
    assert err_locked.code == "FILE_LOCKED"
    assert "Alice" in err_locked.message

    prompts.request = OwnLockOnDocumentRequest()
    err_own_lock = _save_failure(prompts, RuntimeError("boom"), "/tmp/a.odt", "SAVE_FAILED")
    assert err_own_lock.code == "FILE_LOCKED"
    assert "another LibreOffice session of this user" in err_own_lock.message

    prompts.request = None
    prompts.aborted = True
    err_aborted_inplace = _save_failure(prompts, RuntimeError("abort"), "/tmp/a.odt", "SAVE_FAILED", in_place=True)
    assert err_aborted_inplace.code == "FILE_CHANGED_ON_DISK"

    locked_target = tmp_path / "t.odt"
    (tmp_path / ".~lock.t.odt#").write_text("Other,other,host,24.11.2026 10:00,file:///x;", encoding="utf-8")
    err_aborted_locked = _save_failure(prompts, RuntimeError("abort"), str(locked_target), "EXPORT_FAILED")
    assert err_aborted_locked.code == "FILE_LOCKED"

    locked_link = tmp_path / "link.odt"
    try:
        os.symlink(locked_target, locked_link)
    except OSError:
        pass
    else:
        err_aborted_link = _save_failure(prompts, RuntimeError("abort"), str(locked_link), "EXPORT_FAILED")
        assert err_aborted_link.code == "FILE_LOCKED"

    prompts.aborted = False
    err_fallback = _save_failure(prompts, RuntimeError("disk full"), "/tmp/a.odt", "SAVE_FAILED")
    assert err_fallback.code == "SAVE_FAILED"
    assert "Failed to write /tmp/a.odt: disk full" == err_fallback.message


@pytest.mark.parametrize("via_symlink", [False, True])
def test_document_export_sheet_refuses_locked_target(tmp_path, via_symlink):
    doc = _make_calc_doc(("One", "Two"))
    real_csv = tmp_path / "c.csv"
    real_csv.write_text("keep\n", encoding="utf-8")
    (tmp_path / ".~lock.c.csv#").write_text("Other,other,host,24.11.2026 10:00,file:///x;", encoding="utf-8")

    target = real_csv
    if via_symlink:
        target = tmp_path / "link.csv"
        try:
            os.symlink(real_csv, target)
        except OSError as exc:
            pytest.skip(f"symlinks unsupported: {exc}")

    with patch("plugin.doc.document_file_tools.get_document_type", return_value=DocumentType.CALC), \
         patch("plugin.doc.document_file_tools.resolve_document_by_url", return_value=(None, None)):
        res = DocumentExport().execute(_make_ctx(doc), path=str(target), sheet="One")

    assert res["status"] == "error"
    assert res["code"] == "FILE_LOCKED"
    assert real_csv.read_text(encoding="utf-8") == "keep\n"
    doc.storeToURL.assert_not_called()


def test_abort_prompts_keeps_password_request_over_later_error():
    def _make_interaction_request(req: Any, *, abortable: bool = True, get_error: Exception | None = None) -> Any:
        cont = MagicMock()
        cont.queryInterface.return_value = cont if abortable else None
        interaction = MagicMock()
        interaction.getContinuations.return_value = (cont,)
        if get_error is not None:
            interaction.getRequest.side_effect = get_error
        else:
            interaction.getRequest.return_value = req
        return interaction

    pw_req = PasswordRequest("password required")
    prompts = _AbortPrompts()
    with patch("plugin.doc.document_file_tools.uno.getTypeByName", return_value=object()):
        prompts.handle(_make_interaction_request(pw_req))
        prompts.handle(_make_interaction_request(Exception("damaged")))
        prompts.handle(_make_interaction_request(None, abortable=False, get_error=RuntimeError("unbox failed")))

    assert prompts.aborted is True
    assert prompts.request is pw_req

    # Later non-password requests still overwrite earlier non-password requests.
    first_err = Exception("first")
    second_err = Exception("second")
    prompts_other = _AbortPrompts()
    with patch("plugin.doc.document_file_tools.uno.getTypeByName", return_value=object()):
        prompts_other.handle(_make_interaction_request(first_err))
        prompts_other.handle(_make_interaction_request(second_err))

    assert prompts_other.aborted is True
    assert prompts_other.request is second_err
