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
"""In-process UNO bridge for LibreOffice Draw."""

from __future__ import annotations

from functools import partial
import logging
from typing import TYPE_CHECKING, Any

from com.sun.star.awt import Point

from plugin.doc.compound_undo import UndoLock, UndoStepOrRollback, WriterCompoundUndo, add_undo_action, is_undo_locked
from plugin.draw.layouts import BLANK_LAYOUT_ID
from plugin.framework import async_drain_guard
from plugin.framework.constants import truncate_chat_context
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE, is_calc, is_impress, is_writer
from plugin.framework.errors import (
    ToolExecutionError,
    best_effort,
    best_effort_unless_disposed,
    is_disposal,
    reraise_if_disposed,
    uno_call,
    uno_read,
    uno_write,
)
from plugin.framework.i18n import N_, _
from plugin.framework.queue_executor import Policy, main
from plugin.framework.thread_guard import main_thread_only, unwrap_uno
from plugin.framework.uno_context import (
    create_property_value,
    enum_has_more,
    execute_dispatch,
    get_ctx,
    supports_service,
    uno,
    uno_index_of,
    uno_same,
)
from plugin.framework.uno_listeners import query_dispatch_state
from plugin.framework.vcl_pumping import process_events_to_idle, vcl_pump_active

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

SLIDE_TYPING_WARNING = N_(
    "The user is typing in a text box, so the view was not switched. Tell the user."
)
SLIDE_TYPING_NO_UNDO_WARNING = N_(
    "Ctrl+Z cannot take this back."
)


class PageExchangeRollbackError(RuntimeError):
    """A slide move or page exchange failed and restoring page contents or slide order failed too."""


class SlideMoveUnsupportedError(ToolExecutionError):
    """Fallback slide exchange refused because a page holds state it cannot copy."""


_SLIDE_VIEW_IMPL = "com.sun.star.comp.sd.SdUnoSlideView"
_OUTLINE_VIEW_IMPL = "com.sun.star.comp.sd.SdUnoOutlineView"
_ANNOTATION_SHAPE_TYPE = "com.sun.star.drawing.AnnotationShape"


def shape_type_name(shape: Any) -> str:
    """Return the full UNO shape-type string (e.g. ``com.sun.star.drawing.LineShape``), or ``""``."""
    return uno_read(lambda: str(shape.getShapeType() or ""), "")


def drop_added_shapes(page: Any, before: list[Any]) -> None:
    """Remove any shapes on *page* that were not in *before* (skipping internal annotation pins)."""
    guard = 0
    # A failed count reads as 0, so the loop below never starts.
    count = uno_read(lambda: int(page.getCount()), 0)
    while count > len(before) and guard < count + 5:
        guard += 1
        removed = False
        for index in range(count - 1, -1, -1):
            shape = page.getByIndex(index)
            if shape_type_name(shape) == _ANNOTATION_SHAPE_TYPE:
                continue
            if any(uno_same(shape, old) for old in before):
                continue
            if not uno_write(partial(page.remove, shape)):
                return
            removed = True
            break
        if not removed:
            return
        count = uno_read(lambda: int(page.getCount()), -1)
        if count < 0:
            return


def write_layout_keeping(page: Any, layout: Any, keep: list[Any]) -> None:
    """Assign *layout* on *page*, drop newly created placeholders, and restore *keep* shapes.

    Writing ``page.Layout`` runs ``SdPage::SetAutoLayout(layout, true)``
    (``sd/source/core/sdpage.cxx:1701``). When a layout slot is missing,
    ``findAutoLayoutShapesImpl`` (``sd/source/core/sdpage.cxx:1543-1640``) adopts a picture,
    table, media, or OLE shape in its place and resizes it to the placeholder box. The
    adopted shape stays registered as a presentation object until reload
    (``InsertPresObj``, ``sd/source/core/sdpage.cxx:2404-2409``; ``IsPresentationObject`` is
    read-only, ``sd/source/ui/unoidl/unoobj.cxx:118``), and restoring a table's
    ``Transformation`` can shrink its width and height by 1/100 mm.
    """
    # Include every shape on the page, comment pins included, because drop_added_shapes compares counts.
    count = uno_read(lambda: int(page.getCount()), 0)
    before = [page.getByIndex(i) for i in range(count)]
    saved: list[tuple[Any, Any, Any]] = []
    for shape in keep:
        saved.append((
            shape,
            uno_read(lambda: shape.getPropertyValue("Transformation"), None),
            uno_read(lambda: shape.getPropertyValue("IsPlaceholderDependent"), None),
        ))
    page.Layout = layout
    drop_added_shapes(page, before)
    for shape, tf, dep in saved:
        if tf is not None and uno_read(lambda: shape.getPropertyValue("Transformation"), None) != tf:
            shape.setPropertyValue("Transformation", tf)
        # Keep this order: writing Transformation clears IsPlaceholderDependent.
        if dep is not None and uno_read(lambda: shape.getPropertyValue("IsPlaceholderDependent"), None) != dep:
            shape.setPropertyValue("IsPlaceholderDependent", dep)

# Fresh Impress slide defaults. SdDrawDocument::CreatePage (sd/source/core/drawdoc2.cxx)
# copies header/footer, transition, advance, and notes header/footer settings from the
# preceding slide, whereas SdXImpressDocument::InsertSdPage leaves defaults. Speed and
# Duration follow from these properties and are not written directly.
_FRESH_SLIDE_PROPS: tuple[tuple[str, Any], ...] = (
    ("IsFooterVisible", True),
    ("FooterText", ""),
    ("IsPageNumberVisible", False),
    ("IsDateTimeVisible", True),
    ("IsDateTimeFixed", True),
    ("DateTimeText", ""),
    ("DateTimeFormat", 4),
    ("TransitionType", 0),
    ("TransitionSubtype", 0),
    ("TransitionDirection", True),
    ("TransitionFadeColor", 0),
    ("TransitionDuration", 2.0),
    ("Change", 0),
    ("HighResDuration", 1.0),
)
_FRESH_NOTES_PROPS: tuple[tuple[str, Any], ...] = (
    ("IsHeaderVisible", True),
    ("HeaderText", ""),
    ("IsFooterVisible", True),
    ("FooterText", ""),
    ("IsPageNumberVisible", False),
    ("IsDateTimeVisible", True),
    ("IsDateTimeFixed", True),
    ("DateTimeText", ""),
    ("DateTimeFormat", 4),
)


def _reset_inserted_slide_props(page: Any) -> None:
    """Clear slide and notes properties that ``SdDrawDocument::CreatePage`` copied from the template slide."""
    for name, value in _FRESH_SLIDE_PROPS:
        page.setPropertyValue(name, value)
    notes_page = uno_read(lambda: page.getNotesPage(), None)
    if notes_page is not None:
        for name, value in _FRESH_NOTES_PROPS:
            notes_page.setPropertyValue(name, value)


def page_supports_annotations(page: Any) -> bool:
    """True when *page* exposes the three ``XAnnotationAccess`` methods.

    Live Impress and Draw pages implement ``offapi/com/sun/star/office/XAnnotationAccess.idl``
    on ``SdGenericDrawPage`` (``sd/source/ui/inc/unopage.hxx``); ``drawing.DrawPage`` does
    not publish ``XAnnotationAccess`` as a service, so check the methods directly.
    """
    return (
        hasattr(page, "createAnnotationEnumeration")
        and hasattr(page, "createAndInsertAnnotation")
        and hasattr(page, "removeAnnotation")
    )


def iter_page_annotations(page: Any) -> list[Any]:
    """Return annotations on *page* in ``createAnnotationEnumeration`` order."""
    enum = page.createAnnotationEnumeration()
    items: list[Any] = []
    while enum_has_more(enum):
        items.append(enum.nextElement())
    return items


def _snapshot_annotations(page: Any) -> list[tuple[str, str, Any, str, Any, Any]]:
    return [
        (ann.Author, ann.Initials, ann.DateTime, ann.TextRange.getString(), ann.Position, ann.Size)
        for ann in iter_page_annotations(page)
    ]


def _replace_annotations(page: Any, snapshots: list[tuple[str, str, Any, str, Any, Any]]) -> None:
    for existing in iter_page_annotations(page):
        page.removeAnnotation(existing)
    for author, initials, date_time, text, position, size in snapshots:
        ann = page.createAndInsertAnnotation()
        ann.Author = author
        ann.Initials = initials
        ann.DateTime = date_time
        ann.Position = position
        ann.Size = size
        # Plain text only via getString/setString; character formatting inside comments is not preserved.
        ann.TextRange.setString(text)


def _page_has_background(page: Any) -> bool:
    """True when *page* has a custom fill background (``SdDrawPage::getBackground``)."""
    bg = uno_read(lambda: page.getPropertyValue("Background"), None)
    if bg is None:
        return False
    style = uno_read(lambda: bg.getPropertyValue("FillStyle"), None)
    if style is not None and str(getattr(style, "value", style)) == "NONE":
        return False
    return True


def _animation_node_has_effects(node: Any) -> bool:
    """True when *node* contains at least one non-container animation leaf.

    ``SdPage::getAnimationNode`` lazily creates an empty ``ParallelTimeContainer``
    and ``MainSequence::createMainSequence`` (``sd/source/core/CustomAnimationEffect.cxx``)
    appends an empty ``SequenceTimeContainer``, so only non-container leaves count as
    real animations.
    """
    if node is None:
        return False
    if hasattr(node, "createEnumeration"):
        enum = uno_read(lambda: node.createEnumeration(), None)
        if enum is None:
            return False
        while enum_has_more(enum):
            if _animation_node_has_effects(enum.nextElement()):
                return True
        return False
    return True


def _page_has_animations(page: Any) -> bool:
    if not hasattr(page, "getAnimationNode"):
        return False
    root = uno_read(lambda: page.getAnimationNode(), None)
    return _animation_node_has_effects(root)


def _move_commands(from_index: int, to_index: int, count: int) -> list[str]:
    """Shortest ``.uno:MovePage*`` command sequence moving *from_index* to *to_index*."""
    if to_index == 0:
        return [".uno:MovePageFirst"]
    if to_index == count - 1:
        return [".uno:MovePageLast"]
    if to_index > from_index:
        direct = [".uno:MovePageDown"] * (to_index - from_index)
        via_last = [".uno:MovePageLast"] + [".uno:MovePageUp"] * (count - 1 - to_index)
        return via_last if len(via_last) < len(direct) else direct
    direct = [".uno:MovePageUp"] * (from_index - to_index)
    via_first = [".uno:MovePageFirst"] + [".uno:MovePageDown"] * to_index
    return via_first if len(via_first) < len(direct) else direct


def _step_target(cur_index: int, cmd: str, count: int) -> int:
    if cmd == ".uno:MovePageFirst":
        return 0
    if cmd == ".uno:MovePageLast":
        return count - 1
    if cmd == ".uno:MovePageUp":
        return cur_index - 1
    return cur_index + 1


def _order_matches(pages: Any, expected: list[Any]) -> bool:
    if int(pages.getCount()) != len(expected):
        return False
    return all(uno_same(pages.getByIndex(i), expected[i]) for i in range(len(expected)))


def _sub_controller_impl(controller: Any) -> str:
    sub = uno_read(lambda: controller.getPropertyValue("SubController"), None)
    if sub is None:
        return ""
    return uno_read(lambda: str(sub.getImplementationName()), "")


def _is_slide_sorter(controller: Any) -> bool:
    return _sub_controller_impl(controller) == _SLIDE_VIEW_IMPL


def _draw_view_mode_name(controller: Any) -> str:
    mode = uno_read(lambda: controller.getPropertyValue("DrawViewMode"), None)
    if mode is None:
        return "DRAW"
    return mode if isinstance(mode, str) else str(mode.value)


def _impress_view_command(controller: Any) -> str | None:
    """Return the ``.uno:`` command that restores *controller*'s current Impress view."""
    impl = _sub_controller_impl(controller)
    if impl == _SLIDE_VIEW_IMPL:
        return None
    if impl == _OUTLINE_VIEW_IMPL:
        return ".uno:OutlineMode"
    mode_name = _draw_view_mode_name(controller)
    is_master = bool(uno_read(lambda: controller.getPropertyValue("IsMasterPageMode"), False))
    if mode_name == "HANDOUT":
        return ".uno:HandoutMode"
    if mode_name == "NOTES":
        return ".uno:NotesMasterPage" if is_master else ".uno:NotesMode"
    return ".uno:SlideMasterPage" if is_master else ".uno:NormalMultiPaneGUI"


def _shows_slides(controller: Any) -> bool:
    """True when *controller* shows normal slides (not Notes or Handout).

    ``DrawViewShell::FuTemporary`` (``sd/source/ui/view/drviews2.cxx``) passes its
    own ``mePageKind`` to ``SID_INSERTPAGE`` and ``SID_ASSIGN_LAYOUT``, so dispatching
    in Notes or Handout view edits or ignores the wrong page kind.
    """
    return _draw_view_mode_name(controller) not in ("NOTES", "HANDOUT")


def _sorter_deck(doc: Any) -> tuple[Any, Any, int] | None:
    controller = uno_read(lambda: doc.getCurrentController(), None)
    if controller is None or not _is_slide_sorter(controller):
        return None
    pages = uno_read(lambda: doc.getDrawPages(), None)
    count = int(uno_read(lambda: pages.getCount(), 0)) if pages is not None else 0
    return (controller, pages, count) if count > 0 else None


def show_first_slide_in_sorter(doc: Any, *, only_on_last: bool = False) -> Any | None:
    """Make slide 0 current in Slide Sorter before removing slides via UNO.

    UI undo installs ``KeepSlideSorterInSyncWithPageChanges``
    (``sd/source/ui/view/viewshel.cxx:ViewShell::ImpSidUndo``); ``XUndoManager.undo``,
    ``XUndoManager.redo``, and ``XDrawPages.remove`` do not, so removing slides while
    the sorter's current slide is the last slide leaves ``CurrentSlideManager::mpCurrentSlide``
    null and aborts LibreOffice in ``SdUnoSlideView::getCurrentPage``
    (``sd/source/ui/unoidl/SdUnoSlideView.cxx:129-133``).
    With ``only_on_last=True``, switches only when the current slide is the last slide.
    Returns the previous current slide so callers can restore it with
    ``restore_slide_in_sorter`` if it remains in the deck, or None when not in
    Slide Sorter (or when ``only_on_last`` skips the switch).
    """
    if (deck := _sorter_deck(doc)) is None:
        return None
    controller, pages, count = deck
    prev = uno_read(lambda: controller.getCurrentPage(), None)
    if only_on_last and not uno_same(prev, pages.getByIndex(count - 1)):
        return None
    controller.setCurrentPage(pages.getByIndex(0))
    return prev


def restore_slide_in_sorter(doc: Any, page: Any | None) -> None:
    """Restore *page* as the current slide in Slide Sorter when it is still in *doc*."""
    if page is None or (deck := _sorter_deck(doc)) is None:
        return
    controller, pages, count = deck
    if any(uno_same(pages.getByIndex(i), page) for i in range(count)):
        controller.setCurrentPage(page)


class SlideSorterGuard:
    """Move Slide Sorter to slide 0 around a UNO edit and restore the saved slide.

    Removing any slide through UNO while the sorter is on the last slide otherwise
    aborts LibreOffice; see ``show_first_slide_in_sorter``.
    Class, not generator (docs/framework/exception-policy.md), so UNO exceptions
    unwind untouched. Restores via ``best_effort`` unless the document was disposed.
    With ``only_on_last=True``, switches only when Slide Sorter is parked on the last
    slide; callers may reassign ``restore_page`` before exit.
    """

    _doc: Any
    _what: str
    _only_on_last: bool

    def __init__(self, doc: Any, what: str, *, only_on_last: bool = False) -> None:
        self._doc = doc
        self._what = what
        self._only_on_last = only_on_last
        self.restore_page: Any | None = None

    def __enter__(self) -> SlideSorterGuard:
        self.restore_page = show_first_slide_in_sorter(self._doc, only_on_last=self._only_on_last)
        return self

    def __exit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> None:
        if self.restore_page is None or (exc is not None and is_disposal(exc)):
            return
        best_effort(partial(restore_slide_in_sorter, self._doc, self.restore_page), self._what)


def _select_only_slide(controller: Any, page: Any, pages: Any, *, in_sorter: bool) -> None:
    if not in_sorter:
        # Hop through another slide and back to page twice. When the pane's
        # remembered index already matches other, CurrentSlideManager::NotifyCurrentSlideChange
        # (sd/source/ui/slidesorter/controller/SlsCurrentSlideManager.cxx) adds other without
        # clearing the selection, and PageSelector::UpdateCurrentPage
        # (sd/source/ui/slidesorter/controller/SlsPageSelector.cxx:138-159, 288-315) makes
        # the first selected slide current (often page), so selecting page once does not clear
        # it either. Repeating the pair makes the second round clear the selection and leave
        # only page selected. A one-slide deck has no other slide, so it only sets page current.
        if int(pages.getCount()) < 2:
            controller.setCurrentPage(page)
            return
        other = pages.getByIndex(1 if uno_same(pages.getByIndex(0), page) else 0)
        for _idx in range(2):
            controller.setCurrentPage(other)
            controller.setCurrentPage(page)
        return
    controller.setCurrentPage(page)
    # CurrentSlideManager::SwitchCurrentSlide (sd/source/ui/slidesorter/controller/SlsCurrentSlideManager.cxx:126)
    # returns early when page is already current, leaving any multi-selection intact.
    # SdUnoSlideView::select clears the selection and selects only the given XDrawPage sequence.
    if uno is not None and hasattr(controller, "select"):
        uno.invoke(controller, "select", (uno.Any("[]com.sun.star.drawing.XDrawPage", (page,)),))


def _can_pump_for_view_switch() -> bool:
    return async_drain_guard.get_drain_owner() is None and not vcl_pump_active()


def _settle_view_switch(uno_ctx: Any, controller: Any, *, want_sorter: bool) -> bool:
    """Flush Impress's async ``ChangeRequestQueueProcessor`` view switch.

    ``FrameworkHelper::HandleModeChangeSlot``
    (``sd/source/ui/framework/tools/FrameworkHelper.cxx:580``) queues the view
    change via ``Application::PostUserEvent``
    (``sd/source/ui/framework/configuration/ChangeRequestQueueProcessor.cxx:104``).
    Pump VCL through the approved chokepoint so the switch finishes before
    dispatching ``.uno:MovePage*`` or returning (a queued switch left open can
    abort soffice on document close).
    """
    if _is_slide_sorter(controller) == want_sorter:
        return True
    force = main.policy is Policy.test_inline
    for _idx in range(3):
        if not process_events_to_idle(uno_ctx, rounds=1, force=force):
            break
        if _is_slide_sorter(controller) == want_sorter:
            return True
    return _is_slide_sorter(controller) == want_sorter


class _SingleDrawPageContainer:
    """Wrap a single ``XDrawPage`` for documents that expose ``getDrawPage`` but not ``getDrawPages``."""

    _page: Any

    def __init__(self, page: Any) -> None:
        self._page = page

    def getCount(self) -> int:
        return 1

    def getByIndex(self, index: int) -> Any:
        if index != 0:
            raise IndexError("Page index %s out of range." % index)
        return self._page


def _own_page_name(page: Any) -> str:
    """Name the user gave *page*, or "" when the slide is unnamed."""
    # An unnamed slide reports "page<Number>" (sd/source/ui/unoidl/unopage.cxx:getPageApiName).
    # Writing that string onto a page at another position stores it as a real name
    # (SdDrawPage::setName), and the slide pane then shows "page3" instead of the default label.
    name = str(page.Name or "")
    number = uno_read(lambda: int(page.Number), 0)
    return "" if name == "page%d" % number else name


def _draw_page_container(doc: Any) -> Any | None:
    """Return an ``XDrawPages``-like object, or None if *doc* has no draw page."""
    if hasattr(doc, "getDrawPages"):
        return uno_read(lambda: doc.getDrawPages(), None)
    if hasattr(doc, "getDrawPage"):
        # getDrawPage on a closed document raises disposal. Propagate DOCUMENT_DISPOSED;
        # other failures become a missing page (None).
        page = uno_read(lambda: doc.getDrawPage(), None)
        if page is not None:
            return _SingleDrawPageContainer(page)
    return None


class DrawBridge:
    doc: Any

    def __init__(self, doc: Any, ctx: Any = None) -> None:
        self.doc = doc
        self._ctx: Any = ctx
        # False when the last fallback move could not register its undo entry;
        # MoveSlide (slide_move) turns that into a tool warning.
        self.last_move_undo_recorded: bool = True
        pages = _draw_page_container(doc)
        if pages is None:
            raise RuntimeError("Provided document has no draw page (Draw/Impress, Writer, or Calc).")
        self._pages: Any = pages

    def _uno_ctx(self) -> Any | None:
        return self._ctx if self._ctx is not None else get_ctx()

    def get_pages(self) -> Any:
        return self._pages

    def get_active_page(self) -> Any | None:
        if supports_service(self.doc, CALC_DOCUMENT_SERVICE):
            try:
                return self.doc.getCurrentController().getActiveSheet().getDrawPage()
            except Exception as exc:
                # A closed Calc doc raises disposal from the active sheet draw page. Re-raise
                # disposal; swallow other errors and continue the missing-page path.
                if is_disposal(exc):
                    raise
        controller = self.doc.getCurrentController()
        if controller is not None and hasattr(controller, "getCurrentPage"):
            page = controller.getCurrentPage()
            if page is not None:
                return page
        # Hidden / headless docs often have no current page; use first slide.
        pages = self.get_pages()
        if pages.getCount() > 0:
            return pages.getByIndex(0)
        return None

    def active_or_ctx_index(self, page_index: Any = None, *, active_page_index: Any = None) -> Any:
        """Explicit page index, else chat active_page_index, else the controller."""
        actual = page_index if page_index is not None else active_page_index
        if actual is None:
            return self.get_active_page_index()
        return actual

    def resolve_page(self, page_index: Any = None, *, active_page_index: Any = None) -> tuple[Any, int]:
        """Resolve a draw page by index for tool ``execute()``.

        One bridge per call: explicit index, else ``active_page_index``, else
        ``get_active_page_index()``. Tools must honor ``ctx.active_page_index``.
        ``ToolExecutionError`` is what ``execute_safe`` returns without a ``Tool execution failed:`` prefix.

        Disposal and any in-range ``getByIndex`` error propagate unchanged.
        """
        actual = self.active_or_ctx_index(page_index, active_page_index=active_page_index)
        pages = self.get_pages()
        count = pages.getCount()
        if type(actual) is not int or actual < 0 or actual >= count:
            raise ToolExecutionError("Page index %s out of range." % actual)
        return pages.getByIndex(actual), actual

    def create_slide(self, index: int | None = None, switch: bool = True) -> tuple[Any, int]:
        """Insert a blank page so it occupies ``index`` (append when omitted).

        Returns ``(page, index)`` for the slot the new page actually occupies.
        Impress ``DrawPage.getNumber()`` is missing, so callers must use this
        index instead of ``get_active_page_index`` after the controller switches.

        ``slide_add(page=N)`` must not pass ``N`` straight to
        ``insertNewByIndex`` and report ``active_page_index=N``. The new
        slide is created one slot later, and the next tool edits the
        previous slide. ``page=0`` never lands at 0, so master
        inheritance treats the new page as its own neighbor.
        ``InsertSdPage`` (``sd/source/ui/unoidl/unomodel.cxx``) inserts
        *after* ``min(count-1, nIndex)``. The new page lands at
        ``min(count-1, n)+1``. Append (``n >= count-1``) happens to land
        at the end, which hides the off-by-one on the default "add at
        end" path. Choose ``n`` so the landing index is the request. A
        request of 0 on a non-empty deck inserts after page 0 (lands at
        1) and moves it to index 0 using the same native-move-then-fallback
        path as ``move_slide``, because ``InsertSdPage`` cannot create a page
        at index 0. The returned page is the object that occupies the
        requested index.
        """
        pages = self.get_pages()
        count = int(pages.getCount())
        if index is None:
            index = count
        return self._insert_page_at(int(index), switch, count)

    def delete_slide(self, index: int) -> None:
        """Deletes the slide at the specified index."""
        pages = self.get_pages()
        page = pages.getByIndex(index)
        last = int(pages.getCount()) - 1
        # In Slide Sorter, CurrentSlideManager::HandleModelChange
        # (sd/source/ui/slidesorter/controller/SlsCurrentSlideManager.cxx:252-260)
        # leaves mpCurrentSlide null when mnCurrentSlideIndex falls past the new
        # end of the deck, and SdUnoSlideView::getCurrentPage
        # (sd/source/ui/unoidl/SdUnoSlideView.cxx:129-133) dereferences it with
        # no null check. Move off the last slide before removing any slide when
        # the sorter is parked on the last slide.
        with SlideSorterGuard(
            self.doc,
            "delete_slide: could not restore the Slide Sorter page",
            only_on_last=True,
        ) as guard:
            pages.remove(page)
            if guard.restore_page is not None and index == last:
                # The slide the sorter was on is gone. Select the new last slide; a
                # 2-slide deck is already on slide 0 from show_first_slide_in_sorter.
                guard.restore_page = pages.getByIndex(last - 1) if last > 1 else None

    def duplicate_slide(self, index: int, switch: bool = True) -> Any:
        """Duplicate the slide via UNO ``XDrawPageDuplicator.duplicate`` (full shape copy)."""
        pages = self.get_pages()
        source = pages.getByIndex(index)
        # DrawingDocument / PresentationDocument implement XDrawPageDuplicator.
        new_page = self.doc.duplicate(source)
        if switch:
            self.set_current_page_index(index + 1)
        return new_page

    def insert_slide_from_master(self, master_index: int | None = None, master_name: str | None = None, after_index: int | None = None, switch: bool = True) -> tuple[Any, int]:
        """Insert a slide after ``after_index`` (default: active) and assign its master.

        The returned index is the slot the new slide occupies. Transform
        ``InsertMasterSlide`` stores that index as the current slide.
        ``insertNewByIndex`` does not place a page at the index it is given;
        ``_insert_page_at`` compensates. See ``create_slide``.
        """
        pages = self.get_pages()
        count = int(pages.getCount())
        if after_index is None:
            after_index = self.get_active_page_index()
        # after_index must be a real int; invalid values raise via int(), not silent append.
        requested = int(after_index) + 1
        master = self._resolve_master(master_index=master_index, master_name=master_name)
        if master is None and (master_index is not None or master_name is not None):
            raise ValueError(f"Master page not found: index={master_index} name={master_name}")

        new_page, landed = self._insert_page_at(requested, switch=False, count=count)
        if master is not None:
            try:
                new_page.MasterPage = master
            except Exception as exc:
                # Failed MasterPage assignment leaves a stray slide. Re-raise disposal; otherwise
                # remove the new page and raise so callers do not treat the insert as success.
                if is_disposal(exc):
                    raise
                log.debug("insert_slide_from_master MasterPage: %s", exc)
                best_effort_unless_disposed(
                    partial(pages.remove, new_page),
                    "insert_slide_from_master could not remove the new page",
                )
                raise RuntimeError("Failed to assign master page: %s" % exc) from exc
        # View follows the real slot. ``_insert_page_at(..., switch=False)``
        # only restores a front-insert; the jump happens after MasterPage
        # is assigned so the shown slide already has its master.
        if switch:
            self.set_current_page_index(landed)
        return new_page, landed

    def _insert_page_at(self, index: int, switch: bool, count: int) -> tuple[Any, int]:
        """Insert a blank page at ``index`` and optionally show it."""
        if index < 0:
            index = 0
        elif index > count:
            index = count
        front_insert = index == 0 and count > 0
        # Capture the view before a front insert. In the fallback exchange the object
        # that was page 0 holds the new slide, so a controller still pointing at it
        # would show the new slide even when activate is false.
        previous = self._controller_page() if (not switch and front_insert) else None
        new_page, landed, exchanged = self._insert_blank_page(index, count)
        self._show_inserted_page(landed, switch, previous, exchanged=exchanged and landed == 0)
        return new_page, landed

    def _insert_blank_page(self, index: int, count: int) -> tuple[Any, int, bool]:
        """Place a new blank page at ``index`` (already clamped to ``0..count``).

        Returns ``(page, landed_index, used_exchange_fallback)``.
        """
        pages = self.get_pages()
        if count == 0 or index >= count:
            # insertNewByIndex(count) lands at the end (or the only slot).
            return pages.insertNewByIndex(count), count, False
        if index == 0:
            self._refuse_exchange_while_editing(0, 0)
            # InsertSdPage inserts after index 0 (lands at 1). Move it to index 0
            # via LibreOffice's native slide move first so the existing first slide
            # keeps its comments, background, footer, visibility, and animations;
            # fall back to swapping page 0 and page 1 when native move is unavailable.
            # InsertSdPage records no undo (sd/source/ui/unoidl/unomodel.cxx), so hold
            # back the move's undo step too; otherwise Ctrl+Z moves the new blank slide
            # back to index 1 instead of removing it.
            blank = pages.insertNewByIndex(0)
            with UndoLock(self.doc):
                try:
                    moved = self._try_native_move(1, 0)
                except PageExchangeRollbackError:
                    # Native moves relocate whole pages, so blank holds no user content.
                    self._remove_page_quietly(pages, blank)
                    raise
                if moved:
                    return blank, 0, False
                try:
                    self._check_fallback_movable(pages, 0, 1)
                    self._exchange_page_contents(pages.getByIndex(0), blank)
                except Exception as exc:
                    if is_disposal(exc):
                        raise
                    if isinstance(exc, PageExchangeRollbackError):
                        # Shapes, comments, or page metadata may not be fully restored
                        # across blank or the temp page; keep the pages so nothing is deleted.
                        log.exception("create_slide could not place the new page at index 0")
                        raise
                    self._remove_page_quietly(pages, blank)
                    if isinstance(exc, SlideMoveUnsupportedError):
                        raise
                    log.exception("create_slide could not place the new page at index 0")
                    raise RuntimeError("Failed to place the new slide at index 0: %s" % exc) from exc
            return pages.getByIndex(0), 0, True
        # 0 < index < count: insert after the page that should precede it.
        # insertNewByIndex(index-1) lands at index.
        return pages.insertNewByIndex(index - 1), index, False

    def _controller_page(self) -> Any | None:
        """Page the view is showing, or None when the controller has none.

        ``get_active_page`` falls back to slide 0. Using that fallback here
        would look like the user was on slide 0 and the front-insert restore
        would move the view.
        """
        return uno_read(lambda: self.doc.getCurrentController().getCurrentPage(), None)

    def _show_inserted_page(self, landed: int, switch: bool, previous: Any, exchanged: bool) -> None:
        if switch:
            self.set_current_page_index(landed)
            return
        if not exchanged or previous is None or landed != 0:
            return

        pages = self.get_pages()
        if pages.getCount() > 1 and uno_same(previous, pages.getByIndex(0)):
            self.set_current_page_index(1)

    def _resolve_master(self, master_index: int | None = None, master_name: str | None = None) -> Any | None:
        # lazy: masters.py imports from bridge.py.
        from plugin.draw.masters import find_master

        return find_master(self.doc, name=master_name, index=master_index)

    def move_slide(self, from_index: int, to_index: int) -> bool:
        """Move the page at *from_index* so it occupies *to_index*.

        First tries LibreOffice's own ``.uno:MovePage{First,Up,Down,Last}``
        commands (``SlideSorterViewShell`` in
        ``sd/source/ui/slidesorter/shell/SlideSorterViewShell.cxx``), which
        move the ``SdPage`` itself and preserve shapes, comments, backgrounds,
        footers, visibility, notes, transitions, and animations. On Impress,
        this switches transiently to Slide Sorter (``.uno:DiaMode``) when the
        current view does not handle the command, then restores the previous
        view and active page.

        When the native move cannot run (for example headless Draw or a
        document without a frame), falls back to bubbling *from_index* to
        *to_index* via neighbor exchanges that carry shapes (with geometry
        restored across ``remove`` / ``add``), page name, layout, master,
        visibility, footer/date/number settings, transition, speaker notes,
        and comments, recorded as a single undo step. Because the fallback
        cannot safely copy page ``Background`` objects or ``XAnimationNode``
        trees, any affected slide that has them raises
        ``SlideMoveUnsupportedError`` before mutating the deck. When slide
        contents or slide order cannot be restored after a failure, this
        raises ``PageExchangeRollbackError`` instead of returning False.
        """
        self.last_move_undo_recorded = True
        pages = self.get_pages()
        count = pages.getCount()
        if from_index < 0 or from_index >= count or to_index < 0 or to_index >= count:
            return False
        if from_index == to_index:
            return True
        self._refuse_exchange_while_editing(from_index, to_index)
        if self._try_native_move(from_index, to_index):
            return True
        self._check_fallback_movable(pages, from_index, to_index)
        try:
            with UndoLock(self.doc):
                self._bubble_page(pages, from_index, to_index)
        except Exception as exc:
            # PageExchangeRollbackError or disposal means shapes, comments, page metadata,
            # or slide order could not be fully restored. Re-raise those; return False only
            # when rollback completed cleanly.
            if is_disposal(exc) or isinstance(exc, PageExchangeRollbackError):
                raise
            log.debug("move_slide reorder failed: %s", exc)
            return False
        self.last_move_undo_recorded = self._record_fallback_move_undo(from_index, to_index)
        return True

    def _record_fallback_move_undo(self, from_index: int, to_index: int, inserted: Any | None = None) -> bool:
        """Add the undo step for a fallback exchange; False when it could not be recorded.

        Replay is skipped when the slide count changed. A front insert passes *inserted*, the
        new page at index 1, and replay then only requires that page to still be there: its
        exchange must run before LibreOffice's undo removes index 1, even after other slides
        were added, or the original first slide goes with it.
        """
        um = uno_read(lambda: unwrap_uno(self.doc).getUndoManager(), None)
        if um is None or is_undo_locked(um):
            return False
        doc = self.doc
        expected_count = int(self.get_pages().getCount())

        def _replay(src_idx: int, dst_idx: int) -> None:
            bridge = DrawBridge(doc)
            pages = bridge.get_pages()
            current_count = int(pages.getCount())
            if inserted is not None:
                if current_count < 2 or not uno_same(pages.getByIndex(1), inserted):
                    log.info("front insert exchange skipped: the inserted slide is no longer at index 1")
                    return
            elif current_count != expected_count:
                log.info(
                    "move_slide undo skipped: slide count changed from %d to %d",
                    expected_count,
                    current_count,
                )
                return
            with UndoLock(doc):
                bridge._bubble_page(pages, src_idx, dst_idx)

        try:
            add_undo_action(
                um,
                _("Move slide"),
                partial(_replay, to_index, from_index),
                partial(_replay, from_index, to_index),
            )
            return True
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("move_slide undo action registration failed: %s", exc)
            return False

    def _dispatch_target(self, *, allow_during_text_edit: bool = False) -> tuple[Any, Any] | None:
        uno_ctx = self._uno_ctx()
        if uno_ctx is None:
            return None
        controller = uno_read(lambda: self.doc.getCurrentController(), None)
        if controller is None or not hasattr(controller, "setCurrentPage"):
            return None
        if uno_read(lambda: controller.getFrame(), None) is None:
            return None
        # Page commands close an open text edit; callers may opt in when the API fallback is unsafe.
        if not allow_during_text_edit and self.user_edits_text():
            return None
        return uno_ctx, controller

    def user_edits_text(self) -> bool:
        """True while a text box on the slide is open for typing.

        The page commands (``.uno:InsertPage`` and its siblings) and switching slides close it, and
        what the user types next is lost or lands in another shape. ``.uno:ChangeCaseToUpper``
        (``SID_TRANSLITERATE_UPPER``) is disabled in ``DrawViewShell::GetCtrlState``
        (``sd/source/ui/view/drviewsf.cxx``) whenever ``GetView()->GetTextEditOutliner()`` is null.
        ``OutlineViewShell::GetCtrlState`` (``sd/source/ui/view/outlnvsh.cxx``) and
        ``NotesPanelViewShell::GetCtrlState`` (``sd/source/ui/view/NotesPanelViewShell.cxx``)
        never disable it, so also require a non-empty ``getSelection()`` (the edited shape is
        selected, while Outline view and an unselected notes panel return ``None``).
        """
        uno_ctx = self._uno_ctx()
        controller = uno_read(lambda: self.doc.getCurrentController(), None)
        frame = uno_read(lambda: controller.getFrame(), None) if controller is not None else None
        if uno_ctx is None or controller is None or frame is None:
            return False
        event = query_dispatch_state(uno_ctx, frame, ".uno:ChangeCaseToUpper")
        if event is None or not event.IsEnabled:
            return False
        return uno_read(lambda: controller.getSelection(), None) is not None

    def _refuse_exchange_while_editing(self, first_index: int, last_index: int) -> None:
        """Refuse a page exchange that cannot safely run while a text edit is open.

        Removing the edited shape closes the edit and can abort LibreOffice on close, and in
        Notes view ``_controller_page()`` is the notes page (matching no slide) so
        ``_swap_notes`` loses notes text because the edited notes shape ignores the write.
        Also refuse when a slide in the range has a custom background or animations so the
        error names typing rather than telling the user to open the Slide Pane.
        """
        if not self.user_edits_text():
            return
        pages = self.get_pages()
        count = int(pages.getCount())
        lo, hi = (first_index, last_index) if first_index <= last_index else (last_index, first_index)
        shown = uno_index_of((pages.getByIndex(i) for i in range(count)), self._controller_page())
        has_blocker = any(
            _page_has_background(pages.getByIndex(i)) or _page_has_animations(pages.getByIndex(i))
            for i in range(lo, hi + 1)
        )
        if shown < 0 or lo <= shown <= hi or has_blocker:
            raise ToolExecutionError(
                _(
                    "The user is typing in a text box. Nothing was changed; try again in a moment, "
                    "or ask the user to click an empty part of the slide."
                ),
                code="USER_IS_TYPING",
            )

    def _dispatch_new_page(self, anchor_index: int, command: str, args: tuple[Any, ...] = ()) -> Any | None:
        """Dispatch a slide-creating command after *anchor_index* and verify where the new page landed."""
        target = self._dispatch_target()
        if target is None:
            return None
        uno_ctx, controller = target
        if not _shows_slides(controller):
            return None

        pages = self.get_pages()
        count = int(pages.getCount())
        before = [pages.getByIndex(i) for i in range(count)]
        prev_page = self._controller_page()
        in_sorter = _is_slide_sorter(controller)
        prev_selection = None if in_sorter else uno_read(lambda: controller.getSelection(), None)
        try:
            _select_only_slide(controller, before[anchor_index], pages, in_sorter=in_sorter)
            execute_dispatch(uno_ctx, controller, command, args)
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("%s dispatch failed: %s", command, exc)
        finally:
            self._restore_controller_page(controller, prev_page)
            self._restore_selection(controller, prev_selection)

        after_count = int(pages.getCount())
        if after_count == count:
            return None
        landed = anchor_index + 1
        if after_count == count + 1:
            new_page = pages.getByIndex(landed)
            expected = [*before[:landed], new_page, *before[landed:]]
            if _order_matches(pages, expected):
                return new_page
        raise ToolExecutionError(
            f"{command} changed the slide count from {count} to {after_count} in an unexpected position."
        )

    def insert_slide_with_undo(self, index: int | None, layout: int | None) -> tuple[Any, int] | None:
        """Insert a slide at *index* via ``.uno:InsertPage`` so LibreOffice records one undo step.

        ``ViewShell::CreateOrDuplicatePage`` (``sd/source/ui/view/viewshe3.cxx``) records
        ``STR_INSERTPAGE`` / ``STR_INSERT_PAGE_DRAW`` and calls ``SdDrawDocument::CreatePage``
        (``sd/source/core/drawdoc2.cxx``), which copies master, background visibility,
        header/footer, transition, advance, and notes header/footer from the preceding slide.
        On Impress, those copied slide and notes settings are reset to fresh-slide defaults so
        the result matches ``InsertSdPage``. Because ``SID_INSERTPAGE`` inserts after the
        current slide (``sd/source/ui/view/drviews2.cxx:DrawViewShell::FuTemporary``),
        index 0 inserts after slide 0 and moves the new slide to index 0 (via native move or
        fallback exchange with undo) inside one ``UndoStepOrRollback`` step.
        """
        count = int(self.get_pages().getCount())
        landed = count if index is None else max(0, min(int(index), count))
        args = (create_property_value("WhatLayout", BLANK_LAYOUT_ID if layout is None else int(layout)),)
        if landed == 0:
            if count == 0:
                return None
            target = self._dispatch_target()
            if target is None or not _shows_slides(target[1]):
                return None
            previous = self._controller_page()
            # Set when the failed exchange could not be reversed. The inserted page may hold the
            # first slide's shapes, so the insertion must not be rolled back.
            stranded: PageExchangeRollbackError | None = None
            with UndoStepOrRollback(self.doc, _("Insert slide")) as undo_group:
                new_page = self._dispatch_new_page(0, ".uno:InsertPage", args)
                if new_page is None:
                    return None
                if is_impress(self.doc):
                    _reset_inserted_slide_props(new_page)
                if self._try_native_move(1, 0):
                    return new_page, 0
                pages = self.get_pages()
                with UndoLock(self.doc):
                    try:
                        self._check_fallback_movable(pages, 1, 0)
                        self._bubble_page(pages, 1, 0)
                    except PageExchangeRollbackError as exc:
                        stranded = exc
                    except Exception as exc:
                        # Without a group nothing rolls the insertion back.
                        if not undo_group.entered and not is_disposal(exc):
                            self._remove_page_quietly(pages, new_page)
                        raise
                    # Update the view inside UndoLock so switching to page 1 (which now holds page 0's
                    # moved comments) lets AnnotationManagerImpl::UpdateTags create its AnnotationShape
                    # without recording a stray "Insert Comment" undo step (annotationmanager.cxx:1047).
                    if stranded is None and previous is not None and uno_same(previous, pages.getByIndex(0)):
                        self.set_current_page_index(1)
                if stranded is None:
                    self._record_fallback_move_undo(1, 0, inserted=new_page)
            if stranded is not None:
                raise stranded
            return pages.getByIndex(0), 0

        new_page = self._dispatch_new_page(landed - 1, ".uno:InsertPage", args)
        if new_page is None:
            return None
        if is_impress(self.doc):
            _reset_inserted_slide_props(new_page)
        return new_page, landed

    def duplicate_slide_with_undo(self, index: int) -> Any | None:
        """Duplicate slide *index* via ``.uno:DuplicatePage`` so LibreOffice records one undo step."""
        return self._dispatch_new_page(index, ".uno:DuplicatePage")

    def assign_layout_with_undo(self, page: Any, index: int, layout: int) -> bool:
        """Apply *layout* via ``.uno:AssignLayout`` so LibreOffice records a ``Slide layout`` undo step.

        ``ViewShell::Implementation::AssignLayout``
        (``sd/source/ui/view/ViewShellImplementation.cxx``) forwards ``WhatPage`` and
        ``WhatLayout`` to ``ProcessModifyPageSlot``. Returns False when the dispatch is
        unavailable, the view does not show slides, or *page* did not take *layout*.
        """
        # On the shown slide, page.Layout removes an empty placeholder even while open for typing;
        # .uno:AssignLayout unmarks it first (sd/source/ui/view/ViewShellImplementation.cxx).
        is_shown = uno_same(self._controller_page(), page)
        target = self._dispatch_target(allow_during_text_edit=is_shown)
        if target is None:
            return False
        uno_ctx, controller = target
        if not _shows_slides(controller):
            return False
        in_sorter = _is_slide_sorter(controller)
        prev_selection = None if in_sorter else uno_read(lambda: controller.getSelection(), None)
        args = (
            create_property_value("WhatPage", int(index)),
            create_property_value("WhatLayout", int(layout)),
        )
        try:
            execute_dispatch(uno_ctx, controller, ".uno:AssignLayout", args)
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug(".uno:AssignLayout dispatch failed: %s", exc)
            return False
        finally:
            self._restore_selection(controller, prev_selection)
        return bool(page.Layout == layout)

    def _try_native_move(self, from_index: int, to_index: int) -> bool:
        """Try moving *from_index* to *to_index* via ``.uno:MovePage*`` and verify the result."""
        target = self._dispatch_target()
        if target is None:
            return False
        uno_ctx, controller = target

        pages = self.get_pages()
        source = pages.getByIndex(from_index)
        prev_page = self._controller_page()
        in_sorter = _is_slide_sorter(controller)

        try:
            moved_direct = self._run_move_commands(
                uno_ctx, controller, pages, source, from_index, to_index, in_sorter=in_sorter
            )
        except PageExchangeRollbackError:
            self._restore_controller_page(controller, prev_page)
            raise
        if moved_direct:
            self._restore_controller_page(controller, prev_page)
            return True

        # Only Impress has a DiaMode slide sorter view; Draw relies on its left pane.
        # Skip DiaMode when a VCL drain owner is active because HandleModeChangeSlot
        # activates SlideSorter asynchronously and we must not nest VCL pumps.
        if in_sorter or not is_impress(self.doc) or not _can_pump_for_view_switch():
            self._restore_controller_page(controller, prev_page)
            return False

        restore_cmd = _impress_view_command(controller)
        moved = False
        try:
            execute_dispatch(uno_ctx, controller, ".uno:DiaMode")
            if _settle_view_switch(uno_ctx, controller, want_sorter=True):
                moved = self._run_move_commands(
                    uno_ctx, controller, pages, source, from_index, to_index, in_sorter=True
                )
        except Exception as exc:
            if is_disposal(exc) or isinstance(exc, PageExchangeRollbackError):
                raise
            log.debug("move_slide native DiaMode dispatch failed: %s", exc)
        finally:
            if restore_cmd is not None:
                def _restore_view() -> None:
                    execute_dispatch(uno_ctx, controller, restore_cmd)
                    _settle_view_switch(uno_ctx, controller, want_sorter=False)

                best_effort_unless_disposed(_restore_view, f"move_slide restore view {restore_cmd} failed")
            # CurrentSlideManager switches the main view asynchronously, so restore the page synchronously.
            self._restore_controller_page(controller, prev_page)
        return moved

    def _run_move_commands(
        self,
        uno_ctx: Any,
        controller: Any,
        pages: Any,
        source: Any,
        from_index: int,
        to_index: int,
        *,
        in_sorter: bool,
    ) -> bool:
        count = int(pages.getCount())
        initial = [pages.getByIndex(i) for i in range(count)]
        expected = list(initial)
        cur = from_index
        # Group every .uno:MovePage* dispatch of one move into a single Ctrl+Z step
        # (SdDrawDocument::MovePages in sd/source/core/drawdoc2.cxx records one "Move slides"
        # step per command). warn=False keeps _insert_blank_page's UndoLock quiet.
        undo = WriterCompoundUndo(self.doc, _("Move slide"), warn=False)
        try:
            _select_only_slide(controller, source, pages, in_sorter=in_sorter)
            for cmd in _move_commands(from_index, to_index, count):
                nxt = _step_target(cur, cmd, count)
                next_order = list(expected)
                next_order.insert(nxt, next_order.pop(cur))
                execute_dispatch(uno_ctx, controller, cmd)
                if not _order_matches(pages, next_order):
                    if not _order_matches(pages, initial):
                        if not self._rollback_native_move(
                            undo, uno_ctx, controller, pages, source, initial, from_index, in_sorter=in_sorter
                        ):
                            raise PageExchangeRollbackError(
                                "Native slide move produced an unexpected order and could not restore "
                                "the original slide order. The deck may be partially reordered."
                            )
                    return False
                expected = next_order
                cur = nxt
        except Exception as exc:
            if is_disposal(exc) or isinstance(exc, PageExchangeRollbackError):
                raise
            log.debug("move_slide native dispatch failed: %s", exc)
            if not _order_matches(pages, initial):
                if not self._rollback_native_move(
                    undo, uno_ctx, controller, pages, source, initial, from_index, in_sorter=in_sorter
                ):
                    raise PageExchangeRollbackError(
                        "Native slide move failed and could not restore the original slide order. "
                        "The deck may be partially reordered. Original error: %s" % exc
                    ) from exc
            return False
        finally:
            undo.close()
        return cur == to_index

    def _rollback_native_move(
        self,
        undo: WriterCompoundUndo,
        uno_ctx: Any,
        controller: Any,
        pages: Any,
        source: Any,
        initial: list[Any],
        from_index: int,
        *,
        in_sorter: bool,
    ) -> bool:
        undo.close()
        if undo.entered and undo.rollback_if_top() and _order_matches(pages, initial):
            return True
        # When the group was not rolled back (for example inside an outer undo group),
        # the forward move is already on the undo stack, so the reverse move must be
        # recorded too or a later Ctrl+Z replays only the forward move
        # (SdrUndoSetPageNum::Undo, svx/source/svdraw/svdundo.cxx). A front insert is
        # still covered by _insert_blank_page's UndoLock.
        self._undo_native_move(uno_ctx, controller, pages, source, from_index, in_sorter=in_sorter)
        return _order_matches(pages, initial)

    def _undo_native_move(
        self,
        uno_ctx: Any,
        controller: Any,
        pages: Any,
        source: Any,
        target_index: int,
        *,
        in_sorter: bool,
    ) -> None:
        count = int(pages.getCount())
        actual = uno_index_of((pages.getByIndex(i) for i in range(count)), source)
        if actual < 0 or actual == target_index:
            return
        try:
            _select_only_slide(controller, source, pages, in_sorter=in_sorter)
            for cmd in _move_commands(actual, target_index, count):
                execute_dispatch(uno_ctx, controller, cmd)
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("move_slide undo native move failed: %s", exc)

    def _restore_controller_page(self, controller: Any, page: Any | None) -> None:
        if page is not None:
            best_effort_unless_disposed(partial(controller.setCurrentPage, page), "restore controller page failed")

    def _restore_selection(self, controller: Any, selection: Any | None) -> None:
        if selection is not None:
            best_effort_unless_disposed(partial(controller.select, selection), "restore controller selection failed")

    def _check_fallback_movable(self, pages: Any, first_index: int, last_index: int) -> None:
        lo, hi = (first_index, last_index) if first_index <= last_index else (last_index, first_index)
        for idx in range(lo, hi + 1):
            page = pages.getByIndex(idx)
            blockers: list[str] = []
            if _page_has_background(page):
                blockers.append("a custom background")
            if _page_has_animations(page):
                blockers.append("animations")
            if blockers:
                raise SlideMoveUnsupportedError(
                    "Cannot move slide without LibreOffice's native slide move: "
                    "slide %d has %s that the fallback cannot carry over. "
                    "Open the Slide Pane in Normal view (or Page Pane in Draw) and try again."
                    % (idx, " and ".join(blockers))
                )

    def _bubble_page(self, pages: Any, start: int, dest: int) -> None:
        """Swap *start* with its neighbor until that slot's content is at *dest*.

        A failed step reverses the swaps already finished, so the page's content
        stays where it was.
        """
        step = 1 if dest > start else -1
        index = start
        swapped: list[int] = []
        try:
            while index != dest:
                neighbor = index + step
                self._exchange_page_contents(pages.getByIndex(index), pages.getByIndex(neighbor))
                swapped.append(index)
                index = neighbor
        except Exception as exc:
            # After PageExchangeRollbackError or disposal during reorder, do not continue swapping.
            # Re-raise immediately before attempting undo exchanges.
            if isinstance(exc, PageExchangeRollbackError) or is_disposal(exc):
                raise
            for prev in reversed(swapped):
                try:
                    self._exchange_page_contents(pages.getByIndex(prev), pages.getByIndex(prev + step))
                except Exception as undo_exc:
                    # A failed undo exchange must not fall through as a clean rollback. Stop and
                    # raise PageExchangeRollbackError unless the failure is disposal or that type.
                    if isinstance(undo_exc, PageExchangeRollbackError) or is_disposal(undo_exc):
                        raise
                    raise PageExchangeRollbackError(
                        "Slide move could not undo a reorder step. The deck may be partially reordered. "
                        "Original error: %s. Undo error: %s" % (exc, undo_exc)
                    ) from undo_exc
            raise

    def _exchange_page_contents(self, first: Any, second: Any) -> None:
        """Swap two pages by moving their shapes and page metadata.

        The temporary page is only a holding area. On Impress,
        ``insertNewByIndex`` gives that page its own placeholders
        (``apply_slide_layout``); those must stay on it and die with it.
        Moving every shape off the temp page would drag them into the deck.
        """
        pages = self.get_pages()
        first_shapes = self._snapshot_shapes(first)
        second_shapes = self._snapshot_shapes(second)
        temp = None
        done: list[tuple[list[Any], Any, Any]] = []
        rollback_failed = False
        try:
            temp = pages.insertNewByIndex(pages.getCount() - 1)
            self._move_shapes(first_shapes, first, temp)
            done.append((first_shapes, first, temp))
            self._move_shapes(second_shapes, second, first)
            done.append((second_shapes, second, first))
            self._move_shapes(first_shapes, temp, second)
            done.append((first_shapes, temp, second))
            self._swap_page_meta(first, second)
        except Exception as exc:
            # Disposal during exchange or rollback must surface as DOCUMENT_DISPOSED, not
            # PageExchangeRollbackError. rollback_failed keeps the temp page when shapes remain.
            try:
                rolled_back = self._rollback_exchange(done)
            except Exception as rollback_exc:
                rollback_failed = True
                if is_disposal(rollback_exc):
                    raise
                if is_disposal(exc):
                    raise exc from rollback_exc
                raise PageExchangeRollbackError(
                    "Slide exchange failed and its rollback failed. Some shapes are on the "
                    "last slide (temporary page). Original error: %s" % rollback_exc
                ) from rollback_exc
            if not rolled_back:
                rollback_failed = True
                if is_disposal(exc):
                    raise
                raise PageExchangeRollbackError(
                    "Slide exchange failed and its rollback failed. Some shapes are on the "
                    "last slide (temporary page). Original error: %s" % exc
                ) from exc
            raise
        finally:
            if temp is not None and not rollback_failed:
                self._remove_page_quietly(pages, temp)

    def _rollback_exchange(self, done: list[tuple[list[Any], Any, Any]]) -> bool:
        """Undo completed shape moves. Metadata undo stays inside the swap.

        Returns True when rollback succeeded, False when it failed.
        """
        try:
            for shapes, src, dest in reversed(done):
                self._move_shapes(shapes, dest, src)
            return True
        except Exception as exc:
            # Rollback failures include disposal. Re-raise disposal instead of returning False
            # so callers see DOCUMENT_DISPOSED rather than PageExchangeRollbackError.
            if is_disposal(exc):
                raise
            log.exception("move_slide restore exchanged pages failed")
            return False

    def _snapshot_shapes(self, page: Any) -> list[Any]:
        count = uno_read(lambda: int(page.getCount()), 0)
        shapes: list[Any] = []
        for i in range(count):
            shape = page.getByIndex(i)
            if shape_type_name(shape) == _ANNOTATION_SHAPE_TYPE:
                # Internal comment pins belong to SdPage::maAnnotations and are recreated by
                # _swap_annotations (SdPage::removeAnnotationNoNotify, sd/source/core/sdpage2.cxx:601).
                continue
            shapes.append(shape)
        return shapes

    def _move_shapes(self, shapes: list[Any], src: Any, dest: Any) -> None:
        """Move *shapes* from *src* to *dest* in order, keeping geometry across ``remove`` / ``add``.

        A shape whose ``SvxShape`` wrapper was created on demand (from ``duplicate()``, file
        load, ``.uno:InsertTable``, or after an earlier wrapper was freed) has
        ``mpImpl->mxCreatedObj == nullptr`` with default ``maPosition=(0,0)`` and
        ``maSize=(100,100)``. On ``dest.add(shape)``, ``SvxShape::Create``
        (``svx/source/unodraw/unoshape.cxx:338-393``) applies those defaults, squashing the
        shape (including lines, polygons, and measure lines, whose ``TRSetBaseGeometry`` ignores
        matrix scale, ``svx/source/svdraw/svdopath.cxx:2931-2957``). Priming ``setPosition`` /
        ``setSize`` before ``remove`` writes the shape's true values into ``maPosition`` /
        ``maSize`` (``unoshape.cxx:1059, 1117``) so ``Create`` re-applies them intact and later
        ``add`` calls return early.

        ``SdPage::Changed`` (``sd/source/core/sdpage.cxx:759-790``) treats ``setSize`` as a
        user resize and clears ``IsPlaceholderDependent`` (the shape's ``SdrObjUserCall``
        pointer to its slide). Clear that flag on master-dependent shapes before transfer and
        restore it in ``finally`` so ``SdXShape::SetMasterDepend``
        (``sd/source/ui/unoidl/unoobj.cxx:1003-1021``) repoints the user call to the current
        slide (``dest`` on success, ``src`` on rollback).
        """
        dependent: list[Any] = []
        for shape in shapes:
            if uno_read(lambda: shape.getPropertyValue("IsPlaceholderDependent"), None) is True:
                dependent.append(shape)
        moved: list[Any] = []
        try:
            for shape in dependent:
                shape.setPropertyValue("IsPlaceholderDependent", False)
            for shape in shapes:
                # SvxCustomShape::getPosition returns the unmirrored top-left
                # (svx/source/unodraw/unoshap2.cxx:1626-1705) while inherited
                # SvxShape::setPosition shifts GetLogicRect (unoshape.cxx:1033-1055).
                # Calling setPosition with the offset shifts by (unmirrored - logic);
                # subtracting that measured error moves back and primes maPosition
                # (see _shift in plugin/draw/shapes.py).
                pos = shape.getPosition()
                shape.setPosition(pos)
                after = shape.getPosition()
                err_x, err_y = after.X - pos.X, after.Y - pos.Y
                if err_x or err_y:
                    shape.setPosition(Point(pos.X - err_x, pos.Y - err_y))
                shape.setSize(shape.getSize())
                src.remove(shape)
                try:
                    dest.add(shape)
                except Exception as exc:
                    if is_disposal(exc):
                        raise
                    best_effort_unless_disposed(partial(src.add, shape), "move_slide return shape to source failed")
                    raise
                moved.append(shape)
        except Exception:
            for shape in moved:
                def _undo_shape_move() -> None:
                    dest.remove(shape)
                    src.add(shape)

                best_effort_unless_disposed(_undo_shape_move, "move_slide undo shape move failed")
            raise
        finally:
            for shape in dependent:
                best_effort_unless_disposed(
                    partial(shape.setPropertyValue, "IsPlaceholderDependent", True),
                    "move_slide restore placeholder dependence failed",
                )

    def _swap_page_meta(self, first: Any, second: Any) -> None:
        """Swap name, layout, master, visibility, footer/date/number, transition, notes, and comments."""
        steps: tuple[tuple[str, Callable[[Any, Any], None]], ...] = (
            ("page names", self._swap_page_names),
            ("page props", self._swap_page_props),
            ("speaker notes", self._swap_notes),
            ("comments", self._swap_annotations),
        )
        done: list[tuple[str, Callable[[Any, Any], None]]] = []
        try:
            for label, step in steps:
                step(first, second)
                done.append((label, step))
        except Exception as exc:
            undo_error: Exception | None = None
            for label, step in reversed(done):
                try:
                    step(first, second)
                except Exception as restore_exc:
                    if is_disposal(restore_exc):
                        raise
                    log.exception("move_slide undo %s failed", label)
                    if undo_error is None:
                        undo_error = restore_exc
            if undo_error is not None and not is_disposal(exc):
                raise PageExchangeRollbackError(
                    "Slide move could not restore page metadata after a failed swap. "
                    "The deck may be partially reordered. Original error: %s" % exc
                ) from undo_error
            raise

    def _swap_page_names(self, first: Any, second: Any) -> None:
        names = uno_read(lambda: (_own_page_name(first), _own_page_name(second)), None)
        if names is None or names[0] == names[1]:
            return
        name_first, name_second = names
        # Clear both slides first so no two pages hold the same real name during
        # the swap; "" leaves a slide unnamed (SdDrawPage::setName).
        try:
            first.Name = ""
            second.Name = ""
            first.Name = name_second
            second.Name = name_first
        except Exception as exc:
            if is_disposal(exc):
                raise

            def _restore_names() -> None:
                first.Name = name_first
                second.Name = name_second

            best_effort_unless_disposed(_restore_names, "move_slide restore names failed")
            raise

    def _swap_page_props(self, first: Any, second: Any) -> None:
        # Background is an SfxItem from the source pool; copying it aborts
        # soffice (handled before fallback by _check_fallback_movable). Layout
        # and MasterPage are references this document owns. The remaining keys
        # are scalar transition, sound, visibility, master-background visibility,
        # footer, date/time, and slide number properties from
        # aDrawPagePropertyMap_Impl (sd/source/ui/unoidl/unopage.cxx).
        # Effect and Speed are omitted: Effect is a second view of Transition*
        # (sd/source/core/EffectMigration.cxx:167, SetFadeEffect) and Speed is a
        # rounded view of TransitionDuration (unopage.cxx:714-722, 1072-1077),
        # so swapping both views would undo the swap and round the duration.
        # HighResDuration avoids Duration's integer rounding (unopage.cxx:1100-1105).
        props = (
            "Layout",
            "MasterPage",
            "TransitionType",
            "TransitionSubtype",
            "TransitionDirection",
            "TransitionFadeColor",
            "HighResDuration",
            "Change",
            "TransitionDuration",
            "Sound",
            "LoopSound",
            "Visible",
            "IsBackgroundVisible",
            "IsBackgroundObjectsVisible",
            "IsFooterVisible",
            "FooterText",
            "IsPageNumberVisible",
            "IsDateTimeVisible",
            "IsDateTimeFixed",
            "DateTimeText",
            "DateTimeFormat",
        )
        applied: list[str] = []
        try:
            for prop in props:
                if self._swap_one_prop(first, second, prop):
                    applied.append(prop)
        except Exception:
            for prop in reversed(applied):
                try:
                    self._swap_one_prop(first, second, prop)
                except Exception:
                    log.exception("move_slide undo page prop %s failed", prop)
            raise

    def _swap_one_prop(self, first: Any, second: Any, prop: str) -> bool:
        """Swap *prop*. Return False when either page does not have it."""
        ok_first, value_first = self._read_page_prop(first, prop)
        ok_second, value_second = self._read_page_prop(second, prop)
        if not ok_first or not ok_second:
            return False
        try:
            unchanged = value_first == value_second
        except Exception:
            unchanged = False
        if unchanged:
            return False
        self._write_page_prop(first, prop, value_second)
        try:
            self._write_page_prop(second, prop, value_first)
        except Exception:
            best_effort_unless_disposed(
                partial(self._write_page_prop, first, prop, value_first),
                f"move_slide restore page prop {prop} failed",
            )
            raise
        return True

    def _read_page_prop(self, page: Any, prop: str) -> tuple[bool, Any]:
        def read() -> tuple[bool, Any]:
            # MasterPage is XMasterPageTarget, not an XPropertySet entry
            # (SdGenericDrawPage::getPropertyValue in sd/source/ui/unoidl/unopage.cxx
            # throws UnknownPropertyException), so it is read through the attribute.
            return True, (page.MasterPage if prop == "MasterPage" else page.getPropertyValue(prop))

        return uno_read(read, (False, None))

    def _write_page_prop(self, page: Any, prop: str, value: Any) -> None:
        if prop == "Layout":
            # The slide's real placeholders already moved with the shapes; drop only the ones this write inserts.
            write_layout_keeping(page, value, self._snapshot_shapes(page))
            return
        if prop == "MasterPage":
            page.MasterPage = value
            return
        # Sound reads as True when the stop-previous-sound flag is set; writing a
        # non-bool sound ("" or XSoundReference) does not clear that flag
        # (sd/source/ui/unoidl/unopage.cxx:731-750, 1196-1210), so clear it first.
        if prop == "Sound" and not isinstance(value, bool):
            page.setPropertyValue(prop, False)
        page.setPropertyValue(prop, value)

    def _swap_notes(self, first: Any, second: Any) -> None:
        # None notes shape is valid; asymmetric None with non-empty notes must raise before
        # writes because notes are not moved with shapes. Empty versus None is a no-op.
        text_first = notes_text(first)
        text_second = notes_text(second)
        if text_first == text_second:
            return
        if text_first is None or text_second is None:
            present = text_first if text_second is None else text_second
            if not present:
                return
            raise RuntimeError(
                "move_slide cannot move speaker notes: the neighboring slide has no notes shape"
            )
        if not set_notes_text(first, text_second):
            raise RuntimeError("move_slide notes shape missing")
        try:
            if not set_notes_text(second, text_first):
                raise RuntimeError("move_slide notes shape missing")
        except Exception:
            best_effort_unless_disposed(partial(set_notes_text, first, text_first), "move_slide restore notes failed")
            raise

    def _swap_annotations(self, first: Any, second: Any) -> None:
        first_ok = page_supports_annotations(first)
        second_ok = page_supports_annotations(second)
        if not first_ok and not second_ok:
            return
        first_anns = _snapshot_annotations(first) if first_ok else []
        second_anns = _snapshot_annotations(second) if second_ok else []
        if not first_anns and not second_anns:
            return
        if not first_ok or not second_ok:
            raise RuntimeError(
                "move_slide cannot move comments: the neighboring slide does not support annotations"
            )
        try:
            _replace_annotations(first, second_anns)
            _replace_annotations(second, first_anns)
        except Exception as exc:
            if is_disposal(exc):
                raise
            restore_error: Exception | None = None
            for page, saved in ((first, first_anns), (second, second_anns)):
                try:
                    _replace_annotations(page, saved)
                except Exception as restore_exc:
                    if is_disposal(restore_exc):
                        raise
                    log.exception("move_slide restore annotations failed")
                    if restore_error is None:
                        restore_error = restore_exc
            if restore_error is not None:
                raise PageExchangeRollbackError(
                    "Slide move could not restore comments after a failed swap; "
                    "some comments may be missing. The deck may be partially reordered. "
                    "Original error: %s" % exc
                ) from restore_error
            raise

    def _remove_page_quietly(self, pages: Any, page: Any) -> None:
        best_effort_unless_disposed(partial(pages.remove, page), "move_slide rollback remove failed")

    def rename_slide(self, index: int, name: str) -> bool:
        try:
            pages = self.get_pages()
            if index < 0 or index >= pages.getCount():
                return False
            pages.getByIndex(index).Name = name
            return True
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("rename_slide failed: %s", exc)
        return False

    def set_current_page_index(self, index: int) -> bool:
        pages = self.get_pages()
        if index < 0 or index >= pages.getCount():
            return False
        page = pages.getByIndex(index)
        controller = self.doc.getCurrentController()
        if controller is not None and hasattr(controller, "setCurrentPage"):
            return uno_write(partial(controller.setCurrentPage, page))
        return False

    def get_active_page_index(self) -> int:
        try:
            page = self.get_active_page()
            # An empty XDrawPage is falsy, so test `is not None`: `if page` would report a blank slide as slide 0.
            if page is not None:
                pages = self.get_pages()
                count = pages.getCount()
                # getNumber() is missing or None on Impress after insert.
                # Only an in-range int may win over identity.
                if hasattr(page, "getNumber"):
                    try:
                        number = page.getNumber()
                        if isinstance(number, int) and not isinstance(number, bool):
                            idx = number - 1
                            if 0 <= idx < count:
                                return idx
                    except Exception as exc:
                        if is_disposal(exc):
                            raise
                        log.debug("page.getNumber failed; using page identity", exc_info=True)

                if (idx := uno_index_of((pages.getByIndex(i) for i in range(count)), page)) >= 0:
                    return idx
                # In Impress Notes view the controller's page is the notes page, not the slide
                # (SdUnoDrawView::getCurrentPage, sd/source/ui/unoidl/SdUnoDrawView.cxx), so match it
                # against each slide's notes page. Only Notes view can match, and Draw pages have no getNotesPage.
                if _draw_view_mode_name(self.doc.getCurrentController()) == "NOTES":
                    notes_pages = (pages.getByIndex(i).getNotesPage() for i in range(count))
                    if (idx := uno_index_of(notes_pages, page)) >= 0:
                        return idx
        except Exception as exc:
            # get_active_page on a closed document raises disposal. Re-raise that; other
            # failures log and fall through to the default index.
            if is_disposal(exc):
                raise
            log.debug("get_active_page_index failed", exc_info=True)
        # Callers outside this package require an int, so a total miss reports 0.
        return 0


def page_size(page: Any) -> tuple[int, int] | None:
    """Both Width and Height must be type int and > 0, else None.

    ``type(x) is int`` so bool is not a size. ``page is None`` → None.
    """
    if page is None:
        return None
    w = getattr(page, "Width", None)
    h = getattr(page, "Height", None)
    if type(w) is not int or type(h) is not int or w <= 0 or h <= 0:
        return None
    return w, h


def _writer_page_style_name_at_cursor(doc: Any) -> str | None:
    """Best-effort page style name from the paragraph at the view cursor."""
    def _body() -> str | None:
        ctrl = doc.getCurrentController()
        vc = ctrl.getViewCursor()
        # vc.getText() is the cursor's XText (header, frame, cell)—doc.getText() is body-only.
        cur = vc.getText().createTextCursorByRange(vc.getStart())
        cur.gotoStartOfParagraph(False)
        psi = cur.getPropertySetInfo()
        for prop in ("PageDescName", "PageStyleName"):
            if not psi.hasPropertyByName(prop):
                continue
            v = cur.getPropertyValue(prop)
            if v is None:
                continue
            s = str(v).strip()
            if s:
                return s
        return None

    return uno_read(_body, None)


def _writer_page_box_for_style(doc: Any, style_name: str) -> dict[str, Any] | None:
    def _body() -> dict[str, Any] | None:
        page_styles = doc.getStyleFamilies().getByName("PageStyles")
        if not page_styles.hasByName(style_name):
            return None
        style = page_styles.getByName(style_name)
        return {
            "style": style_name,
            "landscape": bool(style.getPropertyValue("IsLandscape")),
            "paper": {
                "width": int(style.getPropertyValue("Width")),
                "height": int(style.getPropertyValue("Height")),
            },
            "margins": {
                "left": int(style.getPropertyValue("LeftMargin")),
                "right": int(style.getPropertyValue("RightMargin")),
                "top": int(style.getPropertyValue("TopMargin")),
                "bottom": int(style.getPropertyValue("BottomMargin")),
            },
        }

    return uno_read(_body, None)


def page_box(doc: Any, page: Any = None) -> dict[str, Any] | None:
    """Paper size, margins, and orientation in 1/100 mm for Writer, Draw, or Impress."""
    if is_calc(doc):
        return None
    if is_writer(doc):
        resolved = _writer_page_style_name_at_cursor(doc)
        for name in dict.fromkeys(n for n in (resolved, "Standard", "Default Page Style") if n):
            info = _writer_page_box_for_style(doc, name)
            if info is not None:
                return info
        return None

    target = page if page is not None else DrawBridge(doc).get_active_page()
    if target is None:
        return None
    size = page_size(target)
    if size is None:
        return None
    w, h = size
    return {
        "landscape": w > h,
        "paper": {"width": w, "height": h},
        "margins": {
            "left": uno_read(lambda: int(target.getPropertyValue("BorderLeft")), 0),
            "right": uno_read(lambda: int(target.getPropertyValue("BorderRight")), 0),
            "top": uno_read(lambda: int(target.getPropertyValue("BorderTop")), 0),
            "bottom": uno_read(lambda: int(target.getPropertyValue("BorderBottom")), 0),
        },
    }


def printable_size(info: dict[str, Any]) -> tuple[int, int]:
    """Printable width and height in 1/100 mm for a ``page_box`` result (paper minus margins, never negative)."""
    paper, m = info["paper"], info["margins"]
    return max(0, paper["width"] - m["left"] - m["right"]), max(0, paper["height"] - m["top"] - m["bottom"])


def shape_has_text(shape: Any) -> bool:
    """True when PyUNO exposes XTextRange (getString/setString) on *shape*.

    PyUNO lists only the interfaces in the object's getTypes() (pyuno.cxx PyUNO_getattr ->
    Invocation hasMethod), so the check never calls into the document and never raises.
    GroupShape, TableShape, the notes-page PageShape, and Draw/Impress/Writer ControlShapes
    (SvxShapeControl::getTypes, svx/source/unodraw/unoshap2.cxx:509; SwXShape::getTypes,
    sw/source/core/unocore/unodraw.cxx:1015) have no text interface; every SvxShapeText
    shape (lines, connectors, graphics, OLE) has one. In Calc, ScShapeObj adds XText for
    any SvxShapeText aggregate, controls included (sc/source/ui/unoobj/shapeuno.cxx:108,1375).
    """
    return hasattr(shape, "getString")


def shape_text(shape: Any) -> str | None:
    """Text of *shape*: "" when empty, None when it has no text interface or the read fails.

    A closed document reads "" (SvxUnoTextRangeBase::getString, editeng/source/uno/unotext.cxx).
    Disposal raises DocumentDisposedError.
    """
    if not shape_has_text(shape):
        return None
    return uno_read(lambda: shape.getString(), None)


_NOTES_SHAPE_TYPE = "com.sun.star.presentation.NotesShape"


def find_notes_shape(notes_page: Any) -> Any | None:
    """The NotesShape on an Impress notes page, not whatever sits at index 1.

    A notes-master header, footer, date, or slide number can be inserted
    ahead of the notes body, so getByIndex(1) reads or overwrites the wrong
    shape. Chat context, slide_read_text, the notes tools, and ppt-master
    notes import and enhance share this.
    """
    if notes_page is None:
        return None
    for i in range(uno_read(lambda: notes_page.getCount(), 0)):
        shape = uno_read(partial(notes_page.getByIndex, i), None)
        if shape is not None and shape_type_name(shape) == _NOTES_SHAPE_TYPE:
            return shape
    return None


def notes_shape(page: Any) -> Any | None:
    """Return the NotesShape on *page*'s notes page, or None."""
    if page is None:
        return None
    return find_notes_shape(uno_read(lambda: page.getNotesPage(), None))


def notes_text(page: Any) -> str | None:
    """Read the speaker notes string from a slide page, or None if no NotesShape."""
    return shape_text(notes_shape(page))


def set_notes_text(page: Any, text: str) -> bool:
    """Set the speaker notes string on a slide page. Return True on success, False if no NotesShape."""
    shape = notes_shape(page)
    if shape is None:
        return False
    shape.setString(text)
    return True


@main_thread_only
def get_draw_context_for_chat(model: Any, max_context: int) -> str:
    """Get a Draw/Impress chat summary. max_context is a prefix cap; when the summary is longer, the prefix is returned
    with a blank line and "[... document truncated ...]" appended."""
    try:
        bridge = DrawBridge(model)
        pages = bridge.get_pages()
        active_page = bridge.get_active_page()

        is_impress_doc = is_impress(model)
        doc_type = "Impress Presentation" if is_impress_doc else "Draw Document"

        page_count = uno_call(lambda: pages.getCount(), "Get page count")
        ctx_str = "%s: %s\n" % (doc_type, uno_call(lambda: model.getURL(), "Get document URL") or "Untitled")
        ctx_str += "Total %s: %d\n" % ("Slides" if is_impress_doc else "Pages", page_count)

        # Compare with uno_same: PyUNO can hand out two wrappers for one page, so ``is`` can miss.
        # -1 means the controller's page is not in the deck.
        active_page_idx = uno_index_of(
            (uno_call(partial(pages.getByIndex, i), "Get page by index") for i in range(page_count)),
            active_page,
        )

        ctx_str += "Active %s Index: %d\n" % ("Slide" if is_impress_doc else "Page", active_page_idx)

        # Tip: page size lets the model keep shapes on the slide.
        size = page_size(active_page)
        if size is not None:
            page_w, page_h = size
            ctx_str += "%s Size: width=%d, height=%d (1/100 mm)\n" % (
                "Slide" if is_impress_doc else "Page", page_w, page_h)

        # A blank slide is falsy (see get_active_page_index) but still has speaker notes, so test `is not None`.
        if active_page is not None:
            # Impress-specific: Speaker Notes
            if is_impress_doc:
                sn = notes_text(active_page)
                if sn and sn.strip():
                    ctx_str += "\nSpeaker Notes:\n%s\n" % sn.strip()

            # lazy: tree.py imports bridge.py (cycle) and uno; bridge.py stays importable without UNO.
            from plugin.draw.tree import iter_shape_addresses, shape_summary_line

            ctx_str += "\nShapes on %s %d:\n" % ("Slide" if is_impress_doc else "Page", active_page_idx)
            for address, s, _parent in iter_shape_addresses(active_page):
                ctx_str += shape_summary_line(address, s) + "\n"

        # Active-page context must respect max_context like Writer text. truncate_chat_context
        # caps the full summary including shapes and speaker notes.
        return truncate_chat_context(ctx_str, max_context)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("get_draw_context_for_chat error")
        return "[Unable to read Draw/Impress context. The document may be locked or initializing.]"
