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

import logging
from typing import Any


from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE, is_calc, is_impress, is_writer
from plugin.framework.constants import truncate_chat_context
from plugin.framework.errors import ToolExecutionError, is_disposal, reraise_if_disposed, uno_call, uno_read
from plugin.framework.thread_guard import main_thread_only
from plugin.framework.uno_context import supports_service, uno_same

log = logging.getLogger(__name__)


class PageExchangeRollbackError(RuntimeError):
    """A page exchange failed and putting its shapes back failed too."""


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

    def __init__(self, doc: Any) -> None:
        self.doc = doc
        pages = _draw_page_container(doc)
        if pages is None:
            raise RuntimeError("Provided document has no draw page (Draw/Impress, Writer, or Calc).")
        self._pages: Any = pages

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

    def get_shapes(self, page: Any | None = None) -> list[tuple[str, Any]]:
        from plugin.draw.tree import iter_shape_addresses

        if page is None:
            page = self.get_active_page()
        if page is None:
            raise RuntimeError("No draw page available to list shapes.")
        return [(addr, shape) for addr, shape, _parent in iter_shape_addresses(page)]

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
        1) and exchanges with page 0 — the same reorder ``move_slide``
        uses, because ``InsertSdPage`` cannot create a page at index 0.
        The returned page is the object that occupies the requested
        index.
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
        pages.remove(page)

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
                try:
                    pages.remove(new_page)
                except Exception as rm_exc:
                    if is_disposal(rm_exc):
                        raise
                    log.debug("insert_slide_from_master could not remove the new page: %s", rm_exc)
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
        exchanging = index == 0 and count > 0
        # Capture the view before the exchange. Afterwards the object that
        # was page 0 holds the new slide, so a controller still pointing at
        # it would show the new slide even when activate is false.
        previous = self._controller_page() if (not switch and exchanging) else None
        new_page, landed = self._insert_blank_page(index, count)
        self._show_inserted_page(landed, switch, previous, exchanged=exchanging and landed == 0)
        return new_page, landed

    def _insert_blank_page(self, index: int, count: int) -> tuple[Any, int]:
        """Place a new blank page at ``index`` (already clamped to ``0..count``)."""
        pages = self.get_pages()
        if count == 0 or index >= count:
            # insertNewByIndex(count) lands at the end (or the only slot).
            return pages.insertNewByIndex(count), count
        if index == 0:
            # Lands at 1. Exchange so the new slide occupies index 0 and the
            # previous first slide shifts right. The object at index 0 is what
            # later layout and master writes must touch.
            pages.insertNewByIndex(0)
            try:
                self._exchange_page_contents(pages.getByIndex(0), pages.getByIndex(1))
            except Exception as exc:
                if is_disposal(exc):
                    raise
                log.exception("create_slide could not place the new page at index 0")
                if isinstance(exc, PageExchangeRollbackError):
                    # Shapes may sit on page 1 or the temp page. Removing a page
                    # here could delete them; report where they are instead.
                    raise
                try:
                    pages.remove(pages.getByIndex(1))
                except Exception as rm_exc:
                    if is_disposal(rm_exc):
                        raise
                    log.debug("create_slide could not remove the new page: %s", rm_exc)
                raise RuntimeError("Failed to place the new slide at index 0: %s" % exc) from exc
            return pages.getByIndex(0), 0
        # 0 < index < count: insert after the page that should precede it.
        # insertNewByIndex(index-1) lands at index.
        return pages.insertNewByIndex(index - 1), index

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
        from plugin.draw.masters import find_master

        return find_master(self.doc, name=master_name, index=master_index)

    def move_slide(self, from_index: int, to_index: int) -> bool:
        """Move the page at from_index so it occupies to_index.

        ``XDrawPages.remove`` disposes the source (``XDrawPages.idl``
        has no way to put that page back). A replacement blank page
        that only receives a shallow shape clone keeps position, size,
        a few properties, and text, and drops ``GroupShape``, graphics,
        connectors, and charts. A move to index 0 that then calls
        ``_exchange_page_contents`` returns False with the deck already
        reordered. ``insertNewByIndex`` only creates a blank page, and
        ``InsertSdPage`` (``sd/source/ui/unoidl/unomodel.cxx``) inserts
        after ``min(count-1, nIndex)``, so it cannot create a page at
        index 0. ``XDrawPageDuplicator.duplicate``
        (``SdXImpressDocument::duplicate``) clones the whole page,
        including shapes and notes, and inserts that clone after the
        source. Removing the source leaves the clone in the source
        slot. Neighboring slots then swap by moving those cloned shapes
        (not by constructing new ones) plus page name, layout, master,
        notes, and transition. An unnamed slide stays unnamed, and
        LibreOffice keeps numbering it by position. A failed swap puts
        the shapes back, so
        the clone is still in the original slot and the other slides
        are unchanged. If a reverse neighbor swap fails with an ordinary
        error, this raises PageExchangeRollbackError instead of returning
        False. False still means every reverse swap completed.
        """
        pages = self.get_pages()
        count = pages.getCount()
        if from_index < 0 or from_index >= count or to_index < 0 or to_index >= count:
            return False
        if from_index == to_index:
            return True
        source = pages.getByIndex(from_index)
        try:
            copy = self.doc.duplicate(source)
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("move_slide duplicate failed: %s", exc)
            return False
        try:
            if not self._take_page_name(source, copy):
                log.warning("move_slide: failed to transfer the page name")
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("move_slide name transfer failed: %s", exc)
            self._remove_page_quietly(pages, copy)
            return False
        try:
            pages.remove(source)
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("move_slide remove source failed: %s", exc)
            try:
                if not self._take_page_name(copy, source):
                    log.warning("move_slide undo: failed to restore the page name")
            except Exception as restore_exc:
                if is_disposal(restore_exc):
                    raise
                log.debug("move_slide restore source name failed: %s", restore_exc)
            self._remove_page_quietly(pages, copy)
            return False
        # The clone now occupies from_index. Bubble it to to_index.
        try:
            self._bubble_page(pages, from_index, to_index)
        except Exception as exc:
            # PageExchangeRollbackError or disposal means shapes may remain on the temp page.
            # Re-raise those; return False only when rollback completed cleanly.
            if is_disposal(exc) or isinstance(exc, PageExchangeRollbackError):
                raise
            log.debug("move_slide reorder failed: %s", exc)
            return False
        return True

    def _bubble_page(self, pages: Any, start: int, dest: int) -> None:
        """Swap *start* with its neighbor until that slot's content is at *dest*.

        A failed step reverses the swaps already finished, so the clone stays
        where the source page was.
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
        return [page.getByIndex(i) for i in range(count)]

    def _move_shapes(self, shapes: list[Any], src: Any, dest: Any) -> None:
        """Move *shapes* from *src* to *dest* in order. ``add`` of an inserted shape does not move it."""
        moved: list[Any] = []
        try:
            for shape in shapes:
                src.remove(shape)
                try:
                    dest.add(shape)
                except Exception as exc:
                    if is_disposal(exc):
                        raise
                    try:
                        src.add(shape)
                    except Exception as restore_exc:
                        if is_disposal(restore_exc):
                            raise
                        log.debug("move_slide return shape to source failed", exc_info=True)
                    raise
                moved.append(shape)
        except Exception:
            for shape in moved:
                try:
                    dest.remove(shape)
                    src.add(shape)
                except Exception as restore_exc:
                    if is_disposal(restore_exc):
                        raise
                    log.debug("move_slide undo shape move failed", exc_info=True)
            raise

    def _swap_page_meta(self, first: Any, second: Any) -> None:
        """Swap name, layout, master, notes, and transition. Skip props the page does not have."""
        self._swap_page_names(first, second)
        try:
            self._swap_page_props(first, second)
        except Exception:
            self._restore_swapped_names(first, second)
            raise
        try:
            self._swap_notes(first, second)
        except Exception:
            try:
                self._swap_page_props(first, second)
            except Exception:
                log.exception("move_slide undo page props failed")
            self._restore_swapped_names(first, second)
            raise

    def _restore_swapped_names(self, first: Any, second: Any) -> None:
        try:
            self._swap_page_names(first, second)
        except Exception:
            log.exception("move_slide restore page names failed")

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
            try:
                first.Name = name_first
                second.Name = name_second
            except Exception as restore_exc:
                if is_disposal(restore_exc):
                    raise
                log.debug("move_slide restore names failed", exc_info=True)
            raise

    def _swap_page_props(self, first: Any, second: Any) -> None:
        # Background is an SfxItem from the source pool; copying it aborts
        # soffice. Layout and MasterPage are references this document owns.
        # Effect/Speed/Duration/Change/TransitionDuration are the transition
        # fields SetSlideTransition writes; the duplicate already has them.
        props = ("Layout", "MasterPage", "Effect", "Speed", "Duration", "Change", "TransitionDuration")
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
            try:
                self._write_page_prop(first, prop, value_first)
            except Exception as restore_exc:
                if is_disposal(restore_exc):
                    raise
                log.debug("move_slide restore page prop %s failed", prop, exc_info=True)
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
        # Assigning Layout instantiates placeholders (apply_slide_layout).
        # The slide's real placeholders already moved with the shapes; drop
        # only the ones this write just inserted.
        before = self._snapshot_shapes(page) if prop == "Layout" else None
        if prop == "MasterPage":
            page.MasterPage = value
        else:
            page.setPropertyValue(prop, value)
        if before is not None:
            self._drop_shapes_added_by_prop(page, before)

    def _drop_shapes_added_by_prop(self, page: Any, before: list[Any]) -> None:
        guard = 0
        # A failed count reads as 0, so the loop below never starts.
        count = uno_read(lambda: int(page.getCount()), 0)
        while count > len(before) and guard < count + 5:
            guard += 1
            removed = False
            for index in range(count - 1, -1, -1):
                shape = page.getByIndex(index)
                if any(uno_same(shape, old) for old in before):
                    continue
                try:
                    page.remove(shape)
                except Exception as exc:
                    if is_disposal(exc):
                        raise
                    return
                removed = True
                break
            if not removed:
                return
            try:
                count = int(page.getCount())
            except Exception as exc:
                if is_disposal(exc):
                    raise
                return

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
            try:
                set_notes_text(first, text_first)
            except Exception as restore_exc:
                if is_disposal(restore_exc):
                    raise
                log.debug("move_slide restore notes failed", exc_info=True)
            raise

    def _remove_page_quietly(self, pages: Any, page: Any) -> None:
        try:
            pages.remove(page)
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("move_slide rollback remove failed: %s", exc)

    def _take_page_name(self, source: Any, dest: Any) -> bool:
        try:
            name = _own_page_name(source)
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.warning("move_slide: failed to read source page name: %s", exc)
            return False
        if not name:
            # The duplicate starts unnamed (InsertSdPage(nPos, true) calls SetName(OUString())
            # in sd/source/ui/unoidl/unomodel.cxx), so there is nothing to copy.
            return True
        # Two pages cannot share a real name. Clear the source slide's name first,
        # then give it to the copy. Restore it if the destination rejects it.
        try:
            source.Name = ""
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.warning("move_slide: failed to clear source page name: %s", exc)
            return False
        try:
            dest.Name = name
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.warning("move_slide: failed to assign name to destination page: %s", exc)
            try:
                source.Name = name
            except Exception as restore_exc:
                if is_disposal(restore_exc):
                    raise
                log.warning("move_slide: failed to restore original name: %s", restore_exc)
            return False
        return True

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
            try:
                controller.setCurrentPage(page)
                return True
            except Exception as exc:
                # setCurrentPage disposal must propagate, not return False as a view-switch miss.
                if is_disposal(exc):
                    raise
                log.debug("set_current_page_index failed: %s", exc)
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

                for i in range(count):
                    if uno_same(pages.getByIndex(i), page):
                        return i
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
        try:
            shape = notes_page.getByIndex(i)
            if shape.getShapeType() == _NOTES_SHAPE_TYPE:
                return shape
        except Exception as exc:
            if is_disposal(exc):
                raise
    return None


def notes_text(page: Any) -> str | None:
    """Read the speaker notes string from a slide page, or None if no NotesShape."""
    if page is None:
        return None
    notes_page = uno_read(lambda: page.getNotesPage(), None)
    if notes_page is None:
        return None
    shape = find_notes_shape(notes_page)
    return shape_text(shape)


def set_notes_text(page: Any, text: str) -> bool:
    """Set the speaker notes string on a slide page. Return True on success, False if no NotesShape."""
    if page is None:
        return False
    notes_page = uno_read(lambda: page.getNotesPage(), None)
    if notes_page is None:
        return False
    shape = find_notes_shape(notes_page)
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
        active_page_idx = -1
        for i in range(page_count):
            candidate = uno_call(lambda: pages.getByIndex(i), "Get page by index")
            if uno_same(candidate, active_page):
                active_page_idx = i
                break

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

            from plugin.draw.tree import shape_summary_line

            shapes = bridge.get_shapes(active_page)
            ctx_str += "\nShapes on %s %d:\n" % ("Slide" if is_impress_doc else "Page", active_page_idx)
            for address, s in shapes:
                ctx_str += shape_summary_line(address, s) + "\n"

        # Active-page context must respect max_context like Writer text. truncate_chat_context
        # caps the full summary including shapes and speaker notes.
        return truncate_chat_context(ctx_str, max_context)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("get_draw_context_for_chat error")
        return "[Unable to read Draw/Impress context. The document may be locked or initializing.]"
