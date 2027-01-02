from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, Sequence
from unittest.mock import MagicMock, patch

import pytest

from plugin.doc import text_helpers
from plugin.writer import host_para_props, html_import_styles, record_changes


class _FakePara:
    def __init__(self, style: str, text: str, direct: dict[str, Any] | None = None):
        self.style = style
        self.text = text
        self.direct: dict[str, Any] = dict(direct or {})
        self.written: dict[str, Any] = {}

    def supportsService(self, svc: str) -> bool:
        return svc == "com.sun.star.text.Paragraph"

    def getString(self) -> str:
        return self.text

    def getPropertyStates(self, names):
        return tuple(
            SimpleNamespace(value="DIRECT_VALUE" if n in self.direct else "DEFAULT_VALUE")
            for n in names
        )

    def getPropertyValues(self, names):
        return tuple(self.direct[n] for n in names)

    def getPropertyValue(self, name: str):
        if name == "ParaStyleName":
            return self.style
        if name == "FillStyle":
            return SimpleNamespace(value="NONE")
        return self.direct.get(name)

    def setPropertyValues(self, names: Sequence[str], values: Sequence[Any]) -> None:
        for name, value in zip(names, values):
            self.direct[name] = value
            self.written[name] = value


def _run_restore(paras, hosts, content, *, stamped, first_host_kept, recording=False, list_records=None):
    model = MagicMock()
    model.getPropertyValue.return_value = recording  # RecordChanges
    # conftest's uno mock swallows uno.invoke, so forward calls straight to the fake paragraph.
    with (
        patch.object(record_changes, "record_changes", side_effect=lambda *_a, **_kw: nullcontext()),
        patch.object(text_helpers.uno, "invoke", side_effect=lambda obj, method, args: getattr(obj, method)(*args)),
    ):
        host_para_props.restore_host_para_props(
            model,
            paras,
            hosts,
            content,
            stamped=stamped,
            first_host_kept=first_host_kept,
            list_records=list_records,
        )


def test_raise_if_direct_breaks_lost_verifies_restored_and_rolls_back_missing():
    from types import SimpleNamespace
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import host_para_props

    def _para_with(direct_props: dict[str, Any]) -> MagicMock:
        para = MagicMock()
        para.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
        para.getPropertyStates.side_effect = lambda names: tuple(
            SimpleNamespace(value="DIRECT_VALUE" if n in direct_props else "DEFAULT_VALUE")
            for n in names
        )
        para.getPropertyValues.side_effect = lambda names: tuple(direct_props[n] for n in names)
        return para

    page_before = SimpleNamespace(value="PAGE_BEFORE")
    none_break = SimpleNamespace(value="NONE")

    # 1. Index 0 direct break and non-blocking NONE break on index 1+ are exempt even when count changes.
    hosts_exempt = (
        host_para_props.HostPara("Standard", {"BreakType": page_before}),
        host_para_props.HostPara("Standard", {"BreakType": none_break}),
    )
    host_para_props.raise_if_direct_breaks_lost(
        hosts_exempt, [_para_with({})], first_host_kept=True
    )

    # 2. Restored BreakType + PageDescName + PageNumberOffset on paragraph 2 passes.
    hosts_with_breaks = (
        host_para_props.HostPara("Standard", {}),
        host_para_props.HostPara(
            "Standard",
            {"BreakType": page_before, "PageDescName": "Wide", "PageNumberOffset": 5},
        ),
    )
    restored = _para_with({"BreakType": page_before, "PageDescName": "Wide", "PageNumberOffset": 5})
    host_para_props.raise_if_direct_breaks_lost(
        hosts_with_breaks, [_para_with({}), restored], first_host_kept=True
    )

    # 3. Missing PageNumberOffset on restored PageDescName raises.
    lost_offset = _para_with({"BreakType": page_before, "PageDescName": "Wide", "PageNumberOffset": 0})
    with pytest.raises(ToolExecutionError) as exc_off:
        host_para_props.raise_if_direct_breaks_lost(
            hosts_with_breaks, [_para_with({}), lost_offset], first_host_kept=True
        )
    assert exc_off.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert "Wide" in str(exc_off.value)

    # 4. Shrunk or grown element count without partial_last still raises when later hosts stay unmapped.
    with pytest.raises(ToolExecutionError) as exc_full:
        host_para_props.raise_if_direct_breaks_lost(
            hosts_with_breaks, [_para_with({})], first_host_kept=True, full_document=True
        )
    assert exc_full.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert "target='search'" in str(exc_full.value)

    with pytest.raises(ToolExecutionError) as exc_anc:
        host_para_props.raise_if_direct_breaks_lost(
            hosts_with_breaks,
            [_para_with({}), restored, _para_with({})],
            first_host_kept=True,
            code="OBJECT_IN_ANCHOR_RANGE",
        )
    assert exc_anc.value.code == "OBJECT_IN_ANCHOR_RANGE"

    # 5. Same count with dropped break (e.g. style changed or replaced by table) raises.
    tbl = MagicMock()
    tbl.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    with pytest.raises(ToolExecutionError) as exc_tbl:
        host_para_props.raise_if_direct_breaks_lost(
            hosts_with_breaks, [_para_with({}), tbl], first_host_kept=True
        )
    assert exc_tbl.value.code == "OBJECT_IN_REPLACE_RANGE"

    # 6. partial_last=True maps hosts[-1] to new_elems[-1] when >= 2 elements remain, and raises when collapsed to 1.
    host_para_props.raise_if_direct_breaks_lost(
        hosts_with_breaks,
        [_para_with({}), _para_with({}), restored],
        first_host_kept=True,
        partial_last=True,
    )
    with pytest.raises(ToolExecutionError) as exc_collapse:
        host_para_props.raise_if_direct_breaks_lost(
            hosts_with_breaks, [restored], first_host_kept=True, partial_last=True
        )
    assert exc_collapse.value.code == "OBJECT_IN_REPLACE_RANGE"


def test_raise_if_direct_breaks_lost_pairs_surviving_lines_when_count_changes():
    """A full-region rewrite that adds a line still finds a later paragraph's restored break."""
    from plugin.framework.errors import ToolExecutionError

    page_before = SimpleNamespace(value="PAGE_BEFORE")
    hosts = (
        host_para_props.HostPara("Standard", {}, "Alpha"),
        host_para_props.HostPara("Standard", {"BreakType": page_before}, "Bravo"),
    )

    # Add a line at the end: restore pairs Bravo and puts the break back, so the check passes.
    end0 = _FakePara("Standard", "Alpha")
    end1 = _FakePara("Standard", "Bravo")
    end2 = _FakePara("Standard", "Added")
    _run_restore(
        [end0, end1, end2],
        hosts,
        "<p>Alpha</p><p>Bravo</p><p>Added</p>",
        stamped={},
        first_host_kept=False,
    )
    assert end1.direct["BreakType"] == page_before
    host_para_props.raise_if_direct_breaks_lost(
        hosts, [end0, end1, end2], first_host_kept=False, full_document=True
    )

    # Add a line at the start: Bravo is no longer index 1, and pairing still finds it.
    start0 = _FakePara("Standard", "Added")
    start1 = _FakePara("Standard", "Alpha")
    start2 = _FakePara("Standard", "Bravo")
    _run_restore(
        [start0, start1, start2],
        hosts,
        "<p>Added</p><p>Alpha</p><p>Bravo</p>",
        stamped={},
        first_host_kept=False,
    )
    assert start2.direct["BreakType"] == page_before
    host_para_props.raise_if_direct_breaks_lost(
        hosts, [start0, start1, start2], first_host_kept=False, full_document=True
    )

    # The paired paragraph lost the break: still refuse.
    lost = _FakePara("Standard", "Bravo")
    with pytest.raises(ToolExecutionError) as exc_lost:
        host_para_props.raise_if_direct_breaks_lost(
            hosts,
            [_FakePara("Standard", "Alpha"), lost, _FakePara("Standard", "Added")],
            first_host_kept=False,
            full_document=True,
        )
    assert exc_lost.value.code == "OBJECT_IN_REPLACE_RANGE"

    # Bravo's text is gone, so pairing cannot keep the break.
    with pytest.raises(ToolExecutionError) as exc_drop:
        host_para_props.raise_if_direct_breaks_lost(
            hosts,
            [_FakePara("Standard", "Alpha"), _FakePara("Standard", "Added")],
            first_host_kept=False,
            full_document=True,
        )
    assert exc_drop.value.code == "OBJECT_IN_REPLACE_RANGE"

    # A range replace that keeps the first host does not pair later lines, so a count
    # change still refuses even when Bravo's text survives.
    kept1 = _FakePara("Standard", "Bravo", {"BreakType": page_before})
    with pytest.raises(ToolExecutionError) as exc_kept:
        host_para_props.raise_if_direct_breaks_lost(
            hosts,
            [_FakePara("Standard", "Alpha"), kept1, _FakePara("Standard", "Added")],
            first_host_kept=True,
        )
    assert exc_kept.value.code == "OBJECT_IN_REPLACE_RANGE"


def test_restore_host_para_props_maps_paragraphs_one_to_one():
    from types import SimpleNamespace

    class _FakePara:
        def __init__(self, style: str, direct: dict[str, Any] | None = None, text: str = ""):
            self.style = style
            self.direct: dict[str, Any] = dict(direct or {})
            self.written: dict[str, Any] = {}
            self.text = text

        def supportsService(self, svc: str) -> bool:
            return svc == "com.sun.star.text.Paragraph"

        def getString(self) -> str:
            return self.text

        def getPropertyStates(self, names):
            return tuple(
                SimpleNamespace(value="DIRECT_VALUE" if n in self.direct else "DEFAULT_VALUE")
                for n in names
            )

        def getPropertyValues(self, names):
            return tuple(self.direct[n] for n in names)

        def getPropertyValue(self, name: str):
            if name == "ParaStyleName":
                return self.style
            if name == "FillStyle":
                return SimpleNamespace(value="NONE")
            return self.direct.get(name)

        def setPropertyValues(self, names: Sequence[str], values: Sequence[Any]) -> None:
            """Accept only batched writes so reverting to single-property calls fails."""
            for name, value in zip(names, values):
                self.direct[name] = value
                self.written[name] = value

    hosts = (
        host_para_props.HostPara("Text body", {"ParaWidows": 3, "ParaLeftMargin": 400}, "One"),
        host_para_props.HostPara(
            "Text body",
            {
                "ParaKeepTogether": True,
                "ParaLeftMargin": 1500,
                "ParaRightMargin": 800,
                "ParaBottomMargin": 600,
            },
            "Two",
        ),
        host_para_props.HostPara("Text body", {"ParaWidows": 4}, "Three"),
    )

    # 1. Equal counts: one-to-one mapping, explicit data-lo-para wins, non-stamped direct
    # value from content is kept, stamped value is overwritten, style-changed slot is skipped.
    p0 = _FakePara("Text body", text="One")
    p1 = _FakePara("Text body", {"ParaLeftMargin": 2000, "ParaRightMargin": 300, "ParaBottomMargin": 100}, "Two")
    p2 = _FakePara("Heading 1", text="Three")
    html = (
        '<p data-lo-style="Textbody">One</p>'
        '<p data-lo-style="Textbody" data-lo-para="margin-left:2cm">Two</p>'
        '<h1 data-lo-style="Heading1">Three</h1>'
    )
    _run_restore(
        [p0, p1, p2],
        hosts,
        html,
        stamped={"ParaBottomMargin": 100, "ParaRightMargin": 999},
        first_host_kept=True,
    )
    assert p0.written == {"ParaWidows": 3, "ParaLeftMargin": 400}
    assert p1.written == {"ParaKeepTogether": True, "ParaBottomMargin": 600}
    assert p1.direct["ParaLeftMargin"] == 2000  # explicit data-lo-para won
    assert p1.direct["ParaRightMargin"] == 300  # content direct value (!= stamped) kept
    assert p2.written == {}  # style changed from Text body to Heading 1

    # 2. Count mismatch with first_host_kept=False restores nothing when no line matches.
    r0 = _FakePara("Text body", text="A")
    r1 = _FakePara("Text body", text="B")
    _run_restore([r0, r1], hosts, "<p>A</p><p>B</p>", stamped={}, first_host_kept=False)
    assert r0.written == {}
    assert r1.written == {}

    # 3. Table elements do not advance the block_paras index.
    class _FakeTable(_FakePara):
        def supportsService(self, svc: str) -> bool:
            return False

    para_a = _FakePara("Text body", {"ParaTopMargin": 100})
    table = _FakeTable("Text body")
    para_b = _FakePara("Text body", {"ParaTopMargin": 100})
    table_hosts = (
        host_para_props.HostPara("Text body", {"ParaTopMargin": 100}),
        None,
        host_para_props.HostPara("Text body", {"ParaTopMargin": 600}),
    )
    table_html = (
        '<p data-lo-style="Textbody" data-lo-para="margin-top:1mm">A</p>'
        "<table><tr><td>x</td></tr></table>"
        '<p data-lo-style="Textbody" data-lo-para="margin-top:1mm">B</p>'
    )
    _run_restore(
        [para_a, table, para_b],
        table_hosts,
        table_html,
        stamped={"ParaTopMargin": 100},
        first_host_kept=True,
    )
    assert para_b.written == {}


def test_restore_host_para_props_clears_stamped_values():
    from types import SimpleNamespace

    class _Info:
        def __init__(self, names: set[str]) -> None:
            self._names = names

        def hasPropertyByName(self, prop: str) -> bool:
            return prop in self._names

    class _FakePara:
        def __init__(self, style: str, direct: dict[str, Any] | None = None, text: str = ""):
            self.style = style
            self.direct: dict[str, Any] = dict(direct or {})
            self.written: dict[str, Any] = {}
            self.reset: list[str] = []
            self.text = text

        def supportsService(self, svc: str) -> bool:
            return svc == "com.sun.star.text.Paragraph"

        def getString(self) -> str:
            return self.text

        def getPropertySetInfo(self) -> _Info:
            return _Info(set(self.direct) | {"ParaTopMargin", "ParaBottomMargin", "ParaContextMargin"})

        def getPropertyState(self, name: str):
            return SimpleNamespace(value="DIRECT_VALUE" if name in self.direct else "DEFAULT_VALUE")

        def getPropertyStates(self, names: Sequence[str]):
            return tuple(self.getPropertyState(n) for n in names)

        def getPropertyValues(self, names: Sequence[str]):
            return tuple(self.direct[n] for n in names)

        def getPropertyValue(self, name: str):
            if name == "ParaStyleName":
                return self.style
            if name == "FillStyle":
                return SimpleNamespace(value="NONE")
            return self.direct.get(name)

        def setPropertyValues(self, names: Sequence[str], values: Sequence[Any]) -> None:
            """Accept only batched writes so reverting to single-property calls fails."""
            for name, value in zip(names, values):
                self.direct[name] = value
                self.written[name] = value

        def setPropertiesToDefault(self, names: Sequence[str]) -> None:
            for n in names:
                self.reset.append(n)
                self.direct.pop(n, None)
            # These margin properties share Writer's RES_UL_SPACE item, so resetting one clears its siblings too.
            if set(names) & {"ParaTopMargin", "ParaBottomMargin", "ParaContextMargin"}:
                for sib in ("ParaTopMargin", "ParaBottomMargin", "ParaContextMargin"):
                    self.direct.pop(sib, None)

    # 1. Mapped paragraph with empty host clears stamped props while keeping explicit data-lo-para sibling.
    p0 = _FakePara("Text body", {"ParaWidows": 4, "ParaTopMargin": 500})
    p1 = _FakePara("Text body", {"ParaWidows": 4, "ParaTopMargin": 500, "ParaBottomMargin": 900})
    p2 = _FakePara("Heading 1", {"ParaWidows": 4})
    _run_restore(
        [p0, p1, p2],
        (
            host_para_props.HostPara("Text body", {"ParaWidows": 4, "ParaTopMargin": 500}),
            host_para_props.HostPara("Text body", {}),
            host_para_props.HostPara("Text body", {"ParaLeftMargin": 700}),
        ),
        (
            '<p data-lo-style="Textbody">A</p>'
            '<p data-lo-style="Textbody" data-lo-para="margin-bottom:9mm">B</p>'
            '<h1 data-lo-style="Heading1">C</h1>'
        ),
        stamped={"ParaWidows": 4, "ParaTopMargin": 500},
        first_host_kept=True,
    )
    assert p0.reset == []
    assert set(p1.reset) == {"ParaWidows", "ParaTopMargin"}
    assert p1.direct == {"ParaBottomMargin": 900}
    assert p2.reset == ["ParaWidows"]
    assert p2.written == {}

    # 2a. Count mismatch with stamped props: slot 0 takes hosts[0], later unmapped elements lose
    # stamped props unless explicitly requested via data-lo-para.
    u0 = _FakePara("Text body", {"ParaWidows": 4, "ParaLeftMargin": 1500})
    u1 = _FakePara("Text body", {"ParaWidows": 4, "ParaLeftMargin": 1500})
    u2 = _FakePara("Text body", {"ParaWidows": 4, "ParaLeftMargin": 1500})
    _run_restore(
        [u0, u1, u2],
        (
            host_para_props.HostPara("Text body", {"ParaLeftMargin": 400}),
            host_para_props.HostPara("Text body", {}),
        ),
        '<p>A1</p><p>A2</p><p data-lo-para="margin-left:15mm">B</p>',
        stamped={"ParaWidows": 4, "ParaLeftMargin": 1500},
        first_host_kept=True,
    )
    assert u0.direct == {"ParaLeftMargin": 400}
    assert u1.direct == {}
    assert u2.direct == {"ParaLeftMargin": 1500}

    # 2b. Empty stamp with first_host_kept=True (end paragraph had no direct props): slot 0 still
    # takes hosts[0], while later unmapped paragraphs stay at style values.
    es0 = _FakePara("Text body", {})
    es1 = _FakePara("Text body", {})
    _run_restore(
        [es0, es1],
        (host_para_props.HostPara("Text body", {"ParaLeftMargin": 400}),),
        "<p>A1</p><p>A2</p>",
        stamped={},
        first_host_kept=True,
    )
    assert es0.direct == {"ParaLeftMargin": 400}
    assert es1.direct == {}

    # 2c. Mid-start count mismatch (hosts[0] is None; hosts[1] is ignored on mismatch): slot 0 stays
    # untouched, later elements lose stamp.
    m0 = _FakePara("Text body", {"ParaAdjust": 2, "ParaLeftMargin": 900})
    m1 = _FakePara("Text body", {"ParaAdjust": 2, "ParaLeftMargin": 900})
    m2 = _FakePara("Text body", {"ParaAdjust": 2, "ParaLeftMargin": 900})
    _run_restore(
        [m0, m1, m2],
        (None, host_para_props.HostPara("Text body", {"ParaLeftMargin": 700})),
        "<p>A</p><p>Mid</p><p>B</p>",
        stamped={"ParaAdjust": 2, "ParaLeftMargin": 900},
        first_host_kept=True,
    )
    assert m0.direct == {"ParaAdjust": 2, "ParaLeftMargin": 900}
    assert m0.reset == []
    assert m1.direct == {}
    assert m2.direct == {}

    # 2d. Equal counts with a None slot leave that slot untouched while restoring mapped slots.
    e0 = _FakePara("Text body", {"ParaWidows": 4, "ParaLeftMargin": 900})
    e1 = _FakePara("Text body", {"ParaWidows": 4, "ParaLeftMargin": 900})
    _run_restore(
        [e0, e1],
        (None, host_para_props.HostPara("Text body", {"ParaLeftMargin": 400})),
        "<p>Head</p><p>Rest</p>",
        stamped={"ParaWidows": 4, "ParaLeftMargin": 900},
        first_host_kept=True,
    )
    assert e0.direct == {"ParaWidows": 4, "ParaLeftMargin": 900}
    assert e0.reset == []
    assert e1.direct == {"ParaLeftMargin": 400}

    # 2e. Inline style="..." paragraph overrides win over kept host layout while unmentioned host props survive.
    i0 = _FakePara(
        "Standard",
        {"ParaLeftMargin": 2000, "ParaTopMargin": 1000, "ParaBottomMargin": 0},
    )
    _run_restore(
        [i0],
        (host_para_props.HostPara("Standard", {"ParaLeftMargin": 500, "ParaTopMargin": 0, "ParaBottomMargin": 499}),),
        '<p style="margin-left:2cm; margin-top:1cm">New</p>',
        stamped={"ParaLeftMargin": 500, "ParaTopMargin": 0, "ParaBottomMargin": 499},
        first_host_kept=True,
    )
    assert i0.direct["ParaLeftMargin"] == 2000
    assert i0.direct["ParaTopMargin"] == 1000
    assert i0.direct["ParaBottomMargin"] == 499

    # While Track Changes records, the first block's inline left margin does not count, so the old
    # one comes back over the stamp; its bottom margin and a later block's inline value still win.
    r0 = _FakePara("Standard", {"ParaLeftMargin": 247, "ParaBottomMargin": 0})
    r1 = _FakePara("Standard", {"ParaLeftMargin": 1000})
    _run_restore(
        [r0, r1],
        (
            host_para_props.HostPara("Standard", {"ParaLeftMargin": 500, "ParaBottomMargin": 500}),
            host_para_props.HostPara("Standard", {"ParaLeftMargin": 500}),
        ),
        '<p style="margin-left:1cm; margin-bottom:0">A</p><p style="margin-left:1cm">B</p>',
        stamped={"ParaLeftMargin": 247, "ParaBottomMargin": 0},
        first_host_kept=True,
        recording=True,
    )
    assert r0.direct["ParaLeftMargin"] == 500
    assert r0.direct["ParaBottomMargin"] == 0
    assert r1.direct["ParaLeftMargin"] == 1000

    # 2f. Inline page-break CSS never drops a replaced paragraph's existing page style or direct break,
    # and ignored break-after:avoid does not drop a replaced paragraph's direct keep-with-next.
    page_before = SimpleNamespace(value="PAGE_BEFORE")
    for css_break in ("page-break-before:always", "break-before:page"):
        b0 = _FakePara("Standard", {})
        b1 = _FakePara("Standard", {"BreakType": page_before})
        hosts_landscape = (
            host_para_props.HostPara("Standard", {}),
            host_para_props.HostPara("Standard", {"PageDescName": "Landscape"}),
        )
        _run_restore(
            [b0, b1],
            hosts_landscape,
            f'<p>A</p><p style="{css_break}">B</p>',
            stamped={},
            first_host_kept=True,
        )
        assert b1.direct["PageDescName"] == "Landscape", css_break
        assert b1.direct["BreakType"] == page_before, css_break
        host_para_props.raise_if_direct_breaks_lost(
            hosts_landscape, [b0, b1], first_host_kept=True
        )

    for css_avoid, imported_b1 in (
        ("page-break-after:avoid", {"ParaKeepTogether": True}),
        ("break-after:avoid", {}),
    ):
        a0 = _FakePara("Standard", {})
        a1 = _FakePara("Standard", imported_b1)
        hosts_break = (
            host_para_props.HostPara("Standard", {}),
            host_para_props.HostPara("Standard", {"BreakType": page_before}),
        )
        _run_restore(
            [a0, a1],
            hosts_break,
            f'<p>A</p><p style="{css_avoid}">B</p>',
            stamped={},
            first_host_kept=True,
        )
        assert a1.direct["BreakType"] == page_before, css_avoid
        host_para_props.raise_if_direct_breaks_lost(
            hosts_break, [a0, a1], first_host_kept=True
        )

    k0 = _FakePara("Standard", {})
    k1 = _FakePara("Standard", {})
    _run_restore(
        [k0, k1],
        (
            host_para_props.HostPara("Standard", {}),
            host_para_props.HostPara("Standard", {"ParaKeepTogether": True}),
        ),
        '<p>A</p><p style="break-after:avoid">B</p>',
        stamped={},
        first_host_kept=True,
    )
    assert k1.direct["ParaKeepTogether"] is True


def test_hosts_have_props_ignores_style_only_hosts():
    """A style with no saved properties must not count: a HostPara tuple is always truthy."""
    from plugin.writer.host_para_props import HostPara, hosts_have_props

    assert hosts_have_props((HostPara("Standard", {}), None)) is False
    assert hosts_have_props((HostPara("Standard", {"ParaWidows": 3}), None)) is True


def test_imported_para_props_excludes_break_and_page_desc():
    from plugin.writer.host_para_props import HostPara, imported_para_props

    border = object()
    host = HostPara(
        "Text body",
        {
            "ParaWidows": 4,
            "ParaTopMargin": 500,
            "ParaKeepTogether": True,
            "ParaSplit": False,
            "LeftBorder": border,
            "OutlineLevel": 2,
            "WritingMode": 1,
            "BreakType": "PAGE_BEFORE",
            "PageDescName": "Landscape",
            "PageNumberOffset": 3,
        },
    )
    assert imported_para_props(host) == {
        "ParaWidows": 4,
        "ParaTopMargin": 500,
        "ParaKeepTogether": True,
        "ParaSplit": False,
        "LeftBorder": border,
        "OutlineLevel": 2,
        "WritingMode": 1,
    }
    assert imported_para_props(None) == {}


def test_restore_host_para_props_pairs_surviving_lines_when_count_changes():
    """When counts differ, surviving lines keep their host props and a new line gets none."""
    hosts = (
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 400}, "Contract 12\tPage 1"),
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 800}, "Confidential"),
    )

    # Add a line at the end: the page-number line still matches when the new field reads as 0.
    end0 = _FakePara("Footer", "Contract 12\tPage 0")
    end1 = _FakePara("Footer", "Confidential")
    end2 = _FakePara("Footer", "Added")
    _run_restore(
        [end0, end1, end2],
        hosts,
        "<p>Contract 12\tPage 0</p><p>Confidential</p><p>Added</p>",
        stamped={},
        first_host_kept=False,
    )
    assert end0.written == {"ParaLeftMargin": 400}
    assert end1.written == {"ParaLeftMargin": 800}
    assert end2.written == {}

    # Add a line at the start: the first old line still finds its partner.
    start0 = _FakePara("Footer", "Added")
    start1 = _FakePara("Footer", "Contract 12\tPage 0")
    start2 = _FakePara("Footer", "Confidential")
    _run_restore(
        [start0, start1, start2],
        hosts,
        "<p>Added</p><p>Contract 12\tPage 0</p><p>Confidential</p>",
        stamped={},
        first_host_kept=False,
    )
    assert start0.written == {}
    assert start1.written == {"ParaLeftMargin": 400}
    assert start2.written == {"ParaLeftMargin": 800}

    # Remove a line: the remaining line keeps its own props.
    kept = _FakePara("Footer", "Confidential")
    _run_restore(
        [kept],
        hosts,
        "<p>Confidential</p>",
        stamped={},
        first_host_kept=False,
    )
    assert kept.written == {"ParaLeftMargin": 800}

    # One line with a page number, then a second line added.
    one = (host_para_props.HostPara("Footer", {"ParaLeftMargin": 400}, "Contract 12\tPage 1"),)
    first = _FakePara("Footer", "Contract 12\tPage ")
    second = _FakePara("Footer", "Added")
    _run_restore(
        [first, second],
        one,
        "<p>Contract 12\tPage </p><p>Added</p>",
        stamped={},
        first_host_kept=False,
    )
    assert first.written == {"ParaLeftMargin": 400}
    assert second.written == {}

    # Empty paragraphs pair only between matching lines, not with the inserted line.
    empty_hosts = (
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 400}, "Keep"),
        host_para_props.HostPara("Footer", {"ParaWidows": 3}, ""),
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 800}, "Tail"),
    )
    e0 = _FakePara("Footer", "Added")
    e1 = _FakePara("Footer", "Keep")
    e2 = _FakePara("Footer", "")
    e3 = _FakePara("Footer", "Tail")
    _run_restore(
        [e0, e1, e2, e3],
        empty_hosts,
        "<p>Added</p><p>Keep</p><p></p><p>Tail</p>",
        stamped={},
        first_host_kept=False,
    )
    assert e0.written == {}
    assert e1.written == {"ParaLeftMargin": 400}
    assert e2.written == {"ParaWidows": 3}
    assert e3.written == {"ParaLeftMargin": 800}

    # Lines that differ only by digits keep their own values when the first is removed.
    digit_hosts = (
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 3000}, "Suite 100\tA"),
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 6000}, "Suite 200\tA"),
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 9000}, "Suite 300\tA"),
    )
    d0 = _FakePara("Footer", "Suite 200\tA")
    d1 = _FakePara("Footer", "Suite 300\tA")
    _run_restore(
        [d0, d1],
        digit_hosts,
        "<p>Suite 200\tA</p><p>Suite 300\tA</p>",
        stamped={},
        first_host_kept=False,
    )
    assert d0.written == {"ParaLeftMargin": 6000}
    assert d1.written == {"ParaLeftMargin": 9000}

    # A blank run must not steal the match from a surviving name line.
    blank_hosts = (
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 3000}, "Acme Ltd\tLondon"),
        host_para_props.HostPara("Footer", {}, ""),
        host_para_props.HostPara("Footer", {}, ""),
        host_para_props.HostPara("Footer", {}, ""),
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 6000}, "Confidential\tDraft"),
    )
    b0 = _FakePara("Footer", "Notice")
    b1 = _FakePara("Footer", "")
    b2 = _FakePara("Footer", "")
    b3 = _FakePara("Footer", "")
    b4 = _FakePara("Footer", "Acme Ltd\tLondon")
    b5 = _FakePara("Footer", "")
    b6 = _FakePara("Footer", "Confidential\tDraft")
    _run_restore(
        [b0, b1, b2, b3, b4, b5, b6],
        blank_hosts,
        "<p>Notice</p><p></p><p></p><p></p><p>Acme Ltd\tLondon</p><p></p><p>Confidential\tDraft</p>",
        stamped={},
        first_host_kept=False,
    )
    assert b0.written == {}
    assert b4.written == {"ParaLeftMargin": 3000}
    assert b6.written == {"ParaLeftMargin": 6000}

    # Adding a line on top keeps the old first line's margin and leaves its page style
    # on the new first paragraph.
    page_hosts = (
        host_para_props.HostPara(
            "Text body",
            {"PageDescName": "First Page", "ParaLeftMargin": 400},
            "Agreement title.",
        ),
        host_para_props.HostPara("Text body", {"ParaLeftMargin": 800}, "Bravo clause."),
    )
    p_new = _FakePara("Text body", "Draft notice.")
    p_old = _FakePara("Text body", "Agreement title.")
    p_bravo = _FakePara("Text body", "Bravo clause.")
    _run_restore(
        [p_new, p_old, p_bravo],
        page_hosts,
        "<p>Draft notice.</p><p>Agreement title.</p><p>Bravo clause.</p>",
        stamped={},
        first_host_kept=False,
    )
    assert p_new.written == {}
    assert p_old.written == {"ParaLeftMargin": 400}
    assert "PageDescName" not in p_old.written
    assert p_bravo.written == {"ParaLeftMargin": 800}

    # Unrelated rewrite with a different count restores nothing.
    rewrite_hosts = (
        host_para_props.HostPara("Footer", {"ParaAdjust": 3}, "Title"),
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 400}, ""),
        host_para_props.HostPara("Footer", {"ParaLeftMargin": 800}, "Body"),
    )
    r0 = _FakePara("Footer", "Hello")
    r1 = _FakePara("Footer", "World")
    _run_restore(
        [r0, r1],
        rewrite_hosts,
        "<p>Hello</p><p>World</p>",
        stamped={},
        first_host_kept=False,
    )
    assert r0.written == {}
    assert r1.written == {}


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<ol><li>One</li><li>Two</li><li>Three</li><li>Four</li></ol>", [200, 400, 400, 600]),
        ("<ol><li>One</li><li>Two</li></ol>", [200, 600]),
        ("<ol><li>One</li><li>Two</li><li>Three</li><li>Four</li></ol><p>Plain</p>", [200, 400, 400, 600, None]),
        (
            '<ol><li>One</li><li>Two</li><li>Three</li><li data-lo-para="margin-top:5mm">Four</li></ol>',
            [200, 400, 400, 500],
        ),
    ],
    ids=["grow", "shrink", "trailing_plain", "explicit_last_margin"],
)
def test_restore_host_para_props_list_ends_and_interior(html, expected):
    """With list_records, ends pair with ends, middle items share old interior, and trailing plain stays unmapped."""
    hosts = (
        host_para_props.HostPara("Text body", {"ParaTopMargin": 200}, "One"),
        host_para_props.HostPara("Text body", {"ParaTopMargin": 400}, "Two"),
        host_para_props.HostPara("Text body", {"ParaTopMargin": 600}, "Three"),
    )
    records = html_import_styles.extract_block_lo_styles(html, track_lists=True).records
    paras = [_FakePara("Text body", f"Item{idx}") for idx in range(len(expected))]
    if "margin-top:5mm" in html:
        paras[-1].direct["ParaTopMargin"] = 500
    _run_restore(
        paras,
        hosts,
        html,
        stamped={"ParaTopMargin": 200},
        first_host_kept=True,
        list_records=records,
    )
    assert [p.direct.get("ParaTopMargin") for p in paras] == expected
    if html.endswith("<p>Plain</p>"):
        assert paras[-1].written == {}


@pytest.mark.parametrize(
    "new_count",
    [5, 3],
    ids=["grow_to_five", "shrink_to_three"],
)
def test_restore_host_para_props_list_keeps_word_end_margins(new_count):
    """Word-style lists with top margin on item 0 and bottom margin on the last item keep that shape on resize."""
    hosts = (
        host_para_props.HostPara("Text body", {"ParaTopMargin": 494, "ParaBottomMargin": 0}, "One"),
        host_para_props.HostPara("Text body", {"ParaTopMargin": 0, "ParaBottomMargin": 0}, "Two"),
        host_para_props.HostPara("Text body", {"ParaTopMargin": 0, "ParaBottomMargin": 0}, "Three"),
        host_para_props.HostPara("Text body", {"ParaTopMargin": 0, "ParaBottomMargin": 494}, "Four"),
    )
    html = "<ul>" + "".join(f"<li>Item{idx}</li>" for idx in range(new_count)) + "</ul>"
    records = html_import_styles.extract_block_lo_styles(html, track_lists=True).records
    paras = [_FakePara("Text body", f"Item{idx}") for idx in range(new_count)]
    _run_restore(
        paras,
        hosts,
        html,
        stamped={"ParaTopMargin": 494, "ParaBottomMargin": 0},
        first_host_kept=True,
        list_records=records,
    )
    expected = [(494, 0)] + [(0, 0)] * (new_count - 2) + [(0, 494)]
    assert [(p.direct.get("ParaTopMargin"), p.direct.get("ParaBottomMargin")) for p in paras] == expected


def test_restore_host_para_props_list_strips_breaks_after_first():
    """Added list items never copy BreakType, PageDescName, or PageNumberOffset from the host."""
    page_before = SimpleNamespace(value="PAGE_BEFORE")
    break_hosts = (
        host_para_props.HostPara(
            "Text body",
            {
                "ParaTopMargin": 300,
                "BreakType": page_before,
                "PageDescName": "Landscape",
                "PageNumberOffset": 2,
            },
            "Only",
        ),
    )
    two_html = "<ol><li>Only</li><li>Extra</li><li>Third</li></ol>"
    two_records = html_import_styles.extract_block_lo_styles(two_html, track_lists=True).records
    b0, b1, b2 = (_FakePara("Text body", name) for name in ("Only", "Extra", "Third"))
    _run_restore(
        [b0, b1, b2],
        break_hosts,
        two_html,
        stamped={"ParaTopMargin": 300},
        first_host_kept=True,
        list_records=two_records,
    )
    assert b0.direct == {
        "ParaTopMargin": 300,
        "BreakType": page_before,
        "PageDescName": "Landscape",
        "PageNumberOffset": 2,
    }
    assert b1.direct == {"ParaTopMargin": 300}
    assert b2.direct == {"ParaTopMargin": 300}


def test_restore_host_para_props_list_stops_at_table():
    """A non-paragraph (table) stops list pairing so it and later elements stay unmapped."""
    class _FakeTable(_FakePara):
        def supportsService(self, svc: str) -> bool:
            return False

    hosts = (
        host_para_props.HostPara("Text body", {"ParaTopMargin": 200}, "One"),
        host_para_props.HostPara("Text body", {"ParaTopMargin": 400}, "Two"),
        host_para_props.HostPara("Text body", {"ParaTopMargin": 600}, "Three"),
    )
    grow_html = "<ol><li>One</li><li>Two</li><li>Three</li><li>Four</li></ol>"
    grow_records = html_import_styles.extract_block_lo_styles(grow_html, track_lists=True).records
    after_tbl = _FakePara("Text body", "After")
    tbl = _FakeTable("Text body", "")
    tbl_elems = [_FakePara("Text body", "One"), tbl, after_tbl, _FakePara("Text body", "Extra")]
    _run_restore(
        tbl_elems,
        hosts,
        grow_html,
        stamped={"ParaTopMargin": 200},
        first_host_kept=True,
        list_records=grow_records,
    )
    assert tbl_elems[0].direct.get("ParaTopMargin") == 200
    assert tbl.written == {}
    assert after_tbl.written == {}
    assert tbl_elems[3].written == {}


@pytest.mark.parametrize(
    "new_items",
    [("A", "C", "D"), ("A", "New", "B", "C", "D")],
    ids=["delete_indented", "insert_middle"],
)
def test_restore_host_para_props_list_drops_non_shared_interior_override(new_items):
    """An indent on only one old interior item is not moved onto another item when length changes."""
    hosts = (
        host_para_props.HostPara("Text body", {}, "A"),
        host_para_props.HostPara("Text body", {"ParaLeftMargin": 1000}, "B"),
        host_para_props.HostPara("Text body", {}, "C"),
        host_para_props.HostPara("Text body", {}, "D"),
    )
    html = "<ol>" + "".join(f"<li>{item}</li>" for item in new_items) + "</ol>"
    records = html_import_styles.extract_block_lo_styles(html, track_lists=True).records
    paras = [_FakePara("Text body", item) for item in new_items]
    _run_restore(
        paras,
        hosts,
        html,
        stamped={},
        first_host_kept=True,
        list_records=records,
    )
    assert [p.direct.get("ParaLeftMargin") for p in paras] == [None] * len(new_items)


@pytest.mark.parametrize(
    "new_items",
    [("A", "B", "C"), ("A", "New", "B")],
    ids=["append", "insert_middle"],
)
def test_restore_host_para_props_two_item_word_shape_list(new_items):
    """Growing a two-item Word-shape list gives the middle item top=0 and bottom=0."""
    hosts = (
        host_para_props.HostPara("Text body", {"ParaTopMargin": 494, "ParaBottomMargin": 0}, "A"),
        host_para_props.HostPara("Text body", {"ParaTopMargin": 0, "ParaBottomMargin": 494}, "B"),
    )
    html = "<ol>" + "".join(f"<li>{item}</li>" for item in new_items) + "</ol>"
    records = html_import_styles.extract_block_lo_styles(html, track_lists=True).records
    paras = [_FakePara("Text body", item) for item in new_items]
    _run_restore(
        paras,
        hosts,
        html,
        stamped={"ParaTopMargin": 494, "ParaBottomMargin": 0},
        first_host_kept=True,
        list_records=records,
    )
    assert [(p.direct.get("ParaTopMargin"), p.direct.get("ParaBottomMargin")) for p in paras] == [
        (494, 0),
        (0, 0),
        (0, 494),
    ]


def test_restore_host_para_props_two_item_one_sided_margins():
    """Growing a two-item list with top-only on item 0 and bottom-only on item 1 leaves New with no direct margin."""
    hosts = (
        host_para_props.HostPara("Text body", {"ParaTopMargin": 400}, "A"),
        host_para_props.HostPara("Text body", {"ParaBottomMargin": 500}, "B"),
    )
    html = "<ol><li>A</li><li>New</li><li>B</li></ol>"
    records = html_import_styles.extract_block_lo_styles(html, track_lists=True).records
    paras = [_FakePara("Text body", item) for item in ("A", "New", "B")]
    _run_restore(
        paras,
        hosts,
        html,
        stamped={"ParaTopMargin": 400},
        first_host_kept=True,
        list_records=records,
    )
    assert paras[0].direct == {"ParaTopMargin": 400}
    assert paras[1].direct == {}
    assert paras[2].direct == {"ParaBottomMargin": 500}


def _restore_list_tops(hosts, new_items, stamped):
    html = "<ol>" + "".join(f"<li>{item}</li>" for item in new_items) + "</ol>"
    records = html_import_styles.extract_block_lo_styles(html, track_lists=True).records
    paras = [_FakePara("Text body", item) for item in new_items]
    _run_restore(paras, hosts, html, stamped=stamped, first_host_kept=True, list_records=records)
    return [p.direct.get("ParaTopMargin") for p in paras]


def test_restore_host_para_props_list_pairs_around_table_host():
    """A table inside the replaced range is a None host; the list items around it still pair."""
    spaced = {"ParaTopMargin": 300}
    hosts = (
        host_para_props.HostPara("Text body", spaced, "A"),
        host_para_props.HostPara("Text body", spaced, "B"),
        None,
        host_para_props.HostPara("Text body", spaced, "C"),
    )
    assert _restore_list_tops(hosts, ("A", "B", "X", "Y", "C"), spaced) == [300, 300, 300, 300, 300]


def test_restore_host_para_props_list_mixed_interior_styles_stay_unmapped():
    """Old interior items with different paragraph styles give no shared host, so items between the ends stay unmapped."""
    spaced = {"ParaTopMargin": 300}
    hosts = (
        host_para_props.HostPara("Text body", spaced, "A"),
        host_para_props.HostPara("Text body", spaced, "B"),
        host_para_props.HostPara("List 1", spaced, "C"),
        host_para_props.HostPara("Text body", spaced, "D"),
    )
    assert _restore_list_tops(hosts, ("A", "B", "C", "D", "E"), spaced) == [300, None, None, None, 300]
