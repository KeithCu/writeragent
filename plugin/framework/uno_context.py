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
"""Global UNO component context provider.

Prefer the bootstrap ``_fallback_ctx`` set from the extension's ``self.ctx``.
Calling ``uno.getComponentContext()`` first can return a different context
(standalone test runners: a local pyuno context with no VCL, which segfaults
on Desktop). AGENTS.md: use the extension context, not a fresh UNO context.

All services that need UNO access should call ``get_ctx()`` rather than
storing a ctx reference from ``initialize()``.

Concurrency: this module does **not** make the Writer/Calc document model
safe from any thread — wrap document access with ``guard_uno`` and marshal
UI work through ``MainThread``.
"""

from __future__ import annotations

import logging
import os
import sys
import urllib.parse
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Generator

from plugin.framework.constants import (
    EXTENSION_ID_LIBREHARPER,
    EXTENSION_ID_LIBREPY,
    EXTENSION_ID_WRITERAGENT,
)
from plugin.framework.errors import (
    best_effort,
    is_disposal,
    reraise_if_disposed,
    suppress_disposed,
    uno_call,
    uno_disposal_message,
    uno_read,
)
from plugin.framework.queue_executor import main
from plugin.framework.thread_guard import is_guard_proxy, main_thread_only
from plugin.framework.url_utils import normalize_file_url

log = logging.getLogger("writeragent.context")

# Host boundary: unit tests and child processes import this module without PyUNO.
_uno_mod: Any
try:
    import uno as _uno_impl

    _uno_mod = _uno_impl
except ImportError:
    _uno_mod = None
uno: Any = _uno_mod

_fallback_ctx = None
# id(target) -> (target, proxy). Holding the target keeps the id from being reused.
_component_context_proxies: dict[int, tuple[Any, Any]] = {}
_logged_component_context_fallback = False
# Set by main.py / main_core.py bootstrap; auto-detected from installed packages when unset.
_package_extension_id: str | None = None

# Probe order: LibrePy first when both family OXTs are installed.
_KNOWN_EXTENSION_IDS = (EXTENSION_ID_LIBREPY, EXTENSION_ID_WRITERAGENT, EXTENSION_ID_LIBREHARPER)

# Process image does not change. None means not computed yet (False is a real answer).
_desktop_create_unsafe: bool | None = None
_LO_VERSION_UNSET: Any = object()
_lo_version: tuple[int, int] | None = _LO_VERSION_UNSET

# uno.bin / unopkg register helpers have no VCL. Creating Desktop there SEGVs
# (issue #768). pythonloader often rewrites sys.argv, so also read /proc.
_UNO_HELPER_BASENAMES = frozenset({"uno", "uno.bin", "uno.exe", "unopkg", "unopkg.bin", "unopkg.com", "unopkg.exe"})


def _basename_is_uno_helper(name: str) -> bool:
    return os.path.basename(name).strip().lower() in _UNO_HELPER_BASENAMES


def _linux_process_tokens() -> tuple[str, str, list[str]]:
    """Real process image and args. pythonloader may rewrite ``sys.argv`` (#768)."""
    exe = ""
    comm = ""
    cmdline: list[str] = []
    try:
        exe = os.readlink("/proc/self/exe")
    except OSError:
        pass
    try:
        with open("/proc/self/comm", encoding="utf-8") as comm_file:
            comm = comm_file.read().strip()
    except OSError:
        pass
    try:
        with open("/proc/self/cmdline", "rb") as cmdline_file:
            raw = cmdline_file.read().split(b"\0")
        cmdline.extend(part.decode("utf-8", "replace") for part in raw if part)
    except OSError:
        pass
    return exe, comm, cmdline


def reset_desktop_create_is_unsafe_for_tests() -> None:
    """Drop the cached no-VCL answer.

    ``desktop_create_is_unsafe`` reads argv and ``/proc`` once. Tests patch
    those inputs and must clear the cache or they see the previous process.
    """
    global _desktop_create_unsafe
    _desktop_create_unsafe = None


def _desktop_create_is_unsafe_now() -> bool:
    argv = [str(arg) for arg in sys.argv]
    exe_sys = getattr(sys, "executable", "") or ""
    exe, comm, cmdline = _linux_process_tokens()
    # We match the exe, comm and cmdline[0] only, not every cmdline token,
    # because a soffice argument such as /home/u/uno would otherwise mark the
    # whole session as a no-VCL helper and disable Desktop.
    tokens = (
        argv[0] if argv else "",
        exe_sys,
        exe,
        comm,
        cmdline[0] if cmdline else "",
    )
    return any(tok and _basename_is_uno_helper(tok) for tok in tokens)


def desktop_create_is_unsafe() -> bool:
    """True in uno.bin / unopkg helpers that have no VCL.

    Do not trust ``sys.argv`` alone: pythonloader inside
    ``uno.bin --singleaccept`` often leaves argv as ``['']`` or a .py path.

    The process image does not change, so the first result is cached.
    ``get_desktop`` calls this on every lookup; re-reading ``/proc/self/exe``,
    ``comm``, and ``cmdline`` each time is the same answer. Tests that patch
    argv or ``_linux_process_tokens`` call
    ``reset_desktop_create_is_unsafe_for_tests``.
    """
    global _desktop_create_unsafe
    if _desktop_create_unsafe is not None:
        return _desktop_create_unsafe
    _desktop_create_unsafe = _desktop_create_is_unsafe_now()
    return _desktop_create_unsafe


def is_libreharper() -> bool:
    """Return True if running under the LibreHarper extension."""
    if _package_extension_id is not None:
        return _package_extension_id == EXTENSION_ID_LIBREHARPER
    try:
        from plugin._manifest import MODULES

        return any(m.get("title") == "LibreHarper" for m in cast("list[dict[str, Any]]", MODULES))
    except ImportError:
        return False


def set_fallback_ctx(ctx: Any) -> Any | None:
    """Store the extension's component context; ``get_ctx`` returns it in preference to ``uno.getComponentContext()``.

    Returns the previous fallback ctx so callers can save and restore it.
    """
    global _fallback_ctx
    prev = _fallback_ctx
    _fallback_ctx = ctx
    return prev


def set_package_extension_id(extension_id: str) -> None:
    """Pin the OXT package id used by get_extension_url() (LibrePy vs WriterAgent)."""
    global _package_extension_id
    _package_extension_id = extension_id


def reset_package_extension_id_for_tests() -> None:
    """Clear cached extension id (unit tests only)."""
    global _package_extension_id
    _package_extension_id = None


def resolve_package_extension_id(ctx: Any | None = None) -> str:
    """Return the installed WriterAgent-family extension id (LibrePy or WriterAgent).

    Cache is pinned at bootstrap (``set_package_extension_id``).
    ``get_package_info`` is main-thread only, so off-main without a cache
    returns the WriterAgent default (same as the last-resort below).
    """
    global _package_extension_id
    if _package_extension_id:
        return _package_extension_id

    if not main.is_current():
        return EXTENSION_ID_WRITERAGENT

    pip = get_package_info(ctx)
    if pip is not None:
        for extension_id in _KNOWN_EXTENSION_IDS:
            location = pip.getPackageLocation(extension_id)
            if location:
                _package_extension_id = extension_id
                return extension_id

    # Last resort: default to WriterAgent when no package location matches.
    return EXTENSION_ID_WRITERAGENT


def product_display_name(ctx: Any | None = None) -> str:
    """User-visible product name for dialog titles (LibrePy vs WriterAgent)."""
    if resolve_package_extension_id(ctx) == EXTENSION_ID_LIBREPY:
        return "LibrePy"
    if is_libreharper():
        return "LibreHarper"
    return "WriterAgent"


def _guard_returned_uno(obj: Any) -> Any:
    """Wrap a UNO boundary return. Imports ``guard_uno`` at the call.

    Import ``guard_uno`` here, the same pattern as
    ``get_document_from_frame``. A module-level ``_wrap_uno`` copied in at
    import is a bound function object; patching
    ``plugin.framework.thread_guard.guard_uno`` never sees those returns
    from ``get_ctx``, ``get_desktop``, ``get_active_document``,
    ``get_package_info``, ``get_toolkit``, and ``resolve_document_by_url``.
    PropertyValue media descriptors are not passed through this helper.
    """
    from plugin.framework.thread_guard import guard_uno

    return guard_uno(obj)


def _stable_component_context(ctx: Any) -> Any:
    """Return one object for this component context.

    A context that is already a guard proxy is returned as that object.
    Otherwise one proxy is cached per target. ``_wrap_uno`` builds a new
    ``_UnoThreadGuardProxy`` on every call, so under GUARD_ON
    ``get_ctx() is get_ctx()`` would be False. The release stub returns the
    raw object, so identity holds. The bootstrap context is one long-lived
    PyUNO object. Mocks and guard-off returns stay the raw object, which
    is already stable. MainThread still unwraps before it stores a
    context; that compare is on the raw target.
    """
    if ctx is None or is_guard_proxy(ctx):
        return ctx
    slot = _component_context_proxies.get(id(ctx))
    if slot is not None and slot[0] is ctx:
        return slot[1]
    wrapped = _guard_returned_uno(ctx)
    if is_guard_proxy(wrapped):
        _component_context_proxies[id(ctx)] = (ctx, wrapped)
    return wrapped


@main_thread_only
def get_ctx() -> Any:
    """Return the UNO component context.

    Prefers the bootstrap context stored at extension init. ``uno.getComponentContext()``
    is only used when that fallback is unset (and must not be preferred in test
    runners — see module docstring).
    """
    if _fallback_ctx is not None:
        return _stable_component_context(_fallback_ctx)
    if uno is not None:
        ctx = uno.getComponentContext()
        if ctx is not None:
            # Bootstrap-less unit tests still need this branch. Log once:
            # a non-extension context can lack VCL and segfault on Desktop.
            global _logged_component_context_fallback
            if not _logged_component_context_fallback:
                _logged_component_context_fallback = True
                log.error(
                    "get_ctx: no extension fallback; using uno.getComponentContext() "
                    "(set_fallback_ctx was not called)"
                )
            return _stable_component_context(ctx)
    return None


def resolve_uno_context(ctx: Any) -> Any:
    """Resolve the UNO component context from the tool context or fallback."""
    uno_ctx = getattr(ctx, "ctx", None)
    if uno_ctx is not None:
        return uno_ctx
    return get_ctx()


def get_service_manager(ctx: Any) -> Any | None:
    """Return the UNO ServiceManager from *ctx*, or None."""
    if ctx is None:
        return None
    smgr = getattr(ctx, "ServiceManager", None)
    if smgr is None:
        getter = getattr(ctx, "getServiceManager", None)
        smgr = getter() if callable(getter) else None
    return smgr


def _create_service(ctx: Any | None, service_name: str) -> Any:
    if ctx is None:
        ctx = get_ctx()
    if ctx is None:
        return None
    smgr = get_service_manager(ctx)
    if smgr is None:
        return None
    return _guard_returned_uno(smgr.createInstanceWithContext(service_name, ctx))


@main_thread_only
def get_desktop(ctx: Any | None = None) -> Any:
    """Return the UNO Desktop instance, or None when creating it would SEGV.

    uno.bin / unopkg register helpers have no VCL. ``createInstanceWithContext("com.sun.star.frame.Desktop")`` and
    ``getValueByName(theDesktop)`` on that ctx take SolarMutexGuard → GetYieldMutex and SEGV (issue #768). GUI
    soffice already has Desktop.
    """
    if desktop_create_is_unsafe():
        log.debug("get_desktop skipped: no-VCL helper process (issue #768)")
        return None
    return _create_service(ctx, "com.sun.star.frame.Desktop")


@main_thread_only
def get_active_document(ctx: Any | None = None) -> Any:
    """Return the currently active document model."""
    try:
        desktop = get_desktop(ctx)
        if desktop is None:
            return None
        doc = uno_call(desktop.getCurrentComponent, "Desktop component resolution")
        return _guard_returned_uno(doc)
    except Exception as e:
        # DisposedException from get_desktop() is a plain Exception, so a
        # dying desktop looks like nothing open. uno_call already re-raises
        # disposal from getCurrentComponent.
        reraise_if_disposed(e, uno_disposal_message(e), object_type="Desktop")
        log.exception("get_active_document unexpected exception")
        return None


@main_thread_only
def get_package_info(ctx: Any | None = None) -> Any:
    """Return the PackageInformationProvider singleton."""
    if ctx is None:
        ctx = get_ctx()
    if ctx is None:
        return None
    pip = ctx.getValueByName("/singletons/com.sun.star.deployment.PackageInformationProvider")
    return _guard_returned_uno(pip)


@main_thread_only
def get_extension_url(ctx: Any | None = None, extension_id: str | None = None) -> str:
    """Return the base URL of the extension package, or "" on failure.

    Return "" when there is no provider or the location is empty, not a
    synthetic ``vnd.sun.star.extension://<id>`` URL.
    """
    if extension_id is None:
        extension_id = resolve_package_extension_id(ctx)
    pip = get_package_info(ctx)
    if pip is None:
        log.debug("get_extension_url(%s) failed: no PackageInformationProvider", extension_id)
        return ""
    location = pip.getPackageLocation(extension_id)
    if location:
        return location
    log.debug("get_extension_url(%s) failed: empty package location", extension_id)
    return ""


def get_extension_path(ctx: Any | None = None, extension_id: str | None = None) -> str:
    """Return the local filesystem path of the extension package."""
    url = get_extension_url(ctx, extension_id)
    if not url:
        return ""
    if url.startswith("file://") and uno is not None:
        return str(uno.fileUrlToSystemPath(url))
    # A vnd.sun.star.extension:// URL is not a filesystem path; returning it
    # would make os.path.join treat the URL as a file path.
    return ""


@main_thread_only
def get_toolkit(ctx: Any | None = None) -> Any:
    """Return the ``com.sun.star.awt.Toolkit`` service, or None when ctx or ServiceManager is missing."""
    return _create_service(ctx, "com.sun.star.awt.Toolkit")


def _doc_identity_url(url: Any) -> str:
    """Comparison key for resolve-by-URL.

    Repairs ``file:/`` to ``file:///`` and re-encodes a ``file:`` URL one way before
    :func:`normalize_doc_url`, so LibreOffice's ``Report%20(1).odt`` equals
    ``path_to_file_url``'s ``Report%20%281%29.odt``. :func:`normalize_doc_url` itself
    stays unrepaired so MCP and script keys do not change.
    """
    raw = str(url or "").strip()
    if raw.startswith("file:"):
        raw = urllib.parse.quote(urllib.parse.unquote_to_bytes(normalize_file_url(raw)))
    return normalize_doc_url(raw)


def _file_stat(url: Any) -> os.stat_result | None:
    """Stat of the existing file a ``file:`` URL names, following symlinks, else None.

    st_ino 0 means the OS gave no file identity (Python on Windows when it cannot open the
    file), and two such files would compare equal.
    """
    raw = str(url or "").strip()
    if not raw.startswith("file:") or uno is None:
        return None

    try:
        st = os.stat(uno.fileUrlToSystemPath(normalize_file_url(raw)))
    except Exception:
        # Missing or unreachable file, or a URL LibreOffice cannot convert.
        return None
    return st if st.st_ino else None


def normalize_doc_url(url: Any) -> str:
    """Normalize document URL for comparison (strip, optional trailing slash).

    Shared by resolve-by-URL, MCP doc keys, and document-script stale detection.
    Does not repair ``file:/`` vs ``file:///`` — that is ``url_utils.normalize_file_url``.
    Resolve compares via :func:`_doc_identity_url`, which repairs first.
    """
    if not url:
        return ""
    s = str(url).strip()
    if s.endswith("/") and len(s) > 1:
        s = s[:-1]
    return s


def get_runtime_uid(model: Any) -> str:
    """Stable per-session id for an open component.

    Unlike the document URL, ``RuntimeUID`` exists even for unsaved/untitled
    documents, so it can address a document that has no file on disk yet.
    Returns "" if unavailable.

    Tries ``getRuntimeUID()``, attribute access, and ``getPropertyValue("RuntimeUID")`` in turn
    because LibreOffice builds expose the id through different UNO surfaces. Only plain ``str`` /
    ``int`` values are accepted so auto-mocked UNO attributes (e.g. ``MagicMock.RuntimeUID``)
    cannot masquerade as a real uid.
    """
    for accessor in (
        lambda m: m.getRuntimeUID() if callable(getattr(m, "getRuntimeUID", None)) else None,
        lambda m: getattr(m, "RuntimeUID", None),
        lambda m: m.getPropertyValue("RuntimeUID"),
    ):
        try:
            raw = accessor(model)
            if isinstance(raw, bool):
                continue
            if isinstance(raw, int):
                return str(raw)
            if isinstance(raw, str) and raw:
                return raw
        except Exception:
            log.debug("runtime uid accessor failed", exc_info=True)
            continue
    return ""


# @main_thread_only (same decorator as resolve_document_by_url) prevents
# entering uno_same off the main thread, so an off-thread caller fails
# immediately instead of having proxy __eq__'s RuntimeError swallowed by
# the except Exception fallback below.
@main_thread_only
def uno_same(a: Any, b: Any) -> bool:
    """True when *a* and *b* are the same underlying UNO object.

    PyUNO often hands out **distinct Python wrappers** for one UNO identity,
    so bare ``is`` can miss that a draw shape's
    ``shape.getAnchor().getText()`` is the same header ``XText`` as
    ``style.getPropertyValue("HeaderText")``. ``PyUNO_cmp``
    (``pyuno/source/module/pyuno.cxx``) compares the wrapped UNO ``Any``
    values (UNO interface identity), so ``==`` handles distinct PyUNO
    wrappers.

    When debug thread-guard proxying is on, ``_UnoThreadGuardProxy.__eq__``
    unwraps ``_target`` and compares ``self._target == unwrap_uno(other)``
    (see ``thread_guard.py``), so ``==`` also handles proxy↔unwrapped
    comparisons.

    Ladder:

    1. ``a is b``
    2. try ``a == b`` (covers PyUNO wrapper identity and viral-proxy unwrap)
    3. else False
    """
    if a is b:
        return True
    try:
        if a == b:
            return True
    except Exception:
        log.debug("uno_same equality probe failed", exc_info=True)
    return False


def enum_has_more(enum: Any) -> bool:
    """True when a UNO XEnumeration reports more elements.

    PyUNO maps ``hasMoreElements()`` sal_Bool to Python ``bool`` (``True`` /
    ``False``), not integer ``1``. The ``is True`` check stops pytest
    ``MagicMock`` enums whose default return is another truthy mock.
    """
    return enum.hasMoreElements() is True


def _usable_open_model(elem: Any, *, strict: bool, label: str) -> Any | None:
    # Breaks uno_context <-> scratch_writer import cycle.
    from plugin.framework.scratch_writer import is_scratch_document

    try:
        # The enumeration yields a model, or a controller or window for a frame with no model
        # (OComponentAccess::impl_getFrameComponent, framework/source/helper/ocomponentaccess.cxx);
        # only models are documents.
        if not (hasattr(elem, "getURL") and callable(getattr(elem, "getURL"))):
            return None
        if is_scratch_document(elem):
            return None
        if not strict:
            elem.getCurrentController()
        return elem
    except Exception as e:
        # Leftover hidden HTML-paste Writers can stay on the desktop, and
        # probing them can raise, including PyUNO "Couldn't convert traceback ... getTypes".
        # Skip the component so one broken entry does not abort the walk.
        # Do not log exc_info: formatting a UNO exception can raise the same
        # traceback-conversion RuntimeException.
        log.debug("%s element error: %s", label, type(e).__name__)
        return None


def iter_open_models(
    desktop: Any,
    *,
    strict: bool = True,
    propagate_enum_errors: bool = False,
    label: str = "iter_open_models",
) -> Generator[Any, None, None]:
    """Iterate open document models from desktop components enumeration.

    LibreOffice's desktop enumeration is a finite vector snapshot
    (``OComponentAccess::createEnumeration``, ``OComponentEnumeration::nextElement``
    in ``framework/source/helper``), so the walk needs no limit, and
    ``hasMoreElements`` / ``nextElement`` raise only ``NoSuchElementException``.
    ``createEnumeration()`` raises ``DisposedException("Frame disposed")`` when
    a still-listed frame is in dispose, because ``OFrames::queryFrames`` calls
    ``XFrameImpl::getFrames()`` (which starts with ``checkDisposed()``) on each
    child frame; ``getComponentWindow()`` has the same check for a frame with
    no controller. On disposal, this falls back to walking top-level
    ``desktop.getFrames()`` by index and skips frames that raise or have no
    controller (the already-yielded check handles a mid-walk disposal that the
    snapshot itself does not produce).

    Guards against truthy mock loops.
    Registered scratch documents (see ``plugin.framework.scratch_writer``) are
    skipped: the user did not open them, so they must not be a lookup target,
    count as an open file, or make a single match ambiguous.
    An element that fails to resolve is skipped. By default an enumeration
    failure ends the walk; with *strict*, a disposal is re-raised only when
    ``getFrames()`` raises too, and without it the walk also skips models whose
    ``getCurrentController`` raises. *propagate_enum_errors* overrides *strict*
    and re-raises any remaining enumeration or ``getFrames()`` failure directly
    (needed by ``get_open_documents``, whose contract re-raises runtime errors
    through ``reraise_listener_boundary`` instead of returning a partial list).
    """
    if desktop is None:
        return

    seen: list[Any] = []
    try:
        comps = desktop.getComponents()
        # An empty desktop is [] rather than an error (get_open_documents contract).
        if not comps:
            return
        enum = comps.createEnumeration()
        while enum_has_more(enum):
            elem = enum.nextElement()
            model = _usable_open_model(elem, strict=strict, label=label)
            if model is not None:
                seen.append(model)
                yield model
    except Exception as e:
        if not is_disposal(e):
            if propagate_enum_errors:
                raise
            if strict:
                reraise_if_disposed(e, uno_disposal_message(e), object_type="Desktop")
            return
        # createEnumeration() collects child frames via OFrames::queryFrames(CHILDREN)
        # (framework/source/helper/oframes.cxx), which calls XFrameImpl::getFrames()
        # on each child frame and hits checkDisposed() (framework/source/services/frame.cxx)
        # while a closing frame is still listed (disposing() notifies before removing).
        # Walk top-level desktop.getFrames() instead: OFrames::getCount/getByIndex and
        # XFrameImpl::getController() do not checkDisposed(), while a disposed desktop
        # still throws from Desktop::getFrames().
        try:
            frames = desktop.getFrames()
            count = frames.getCount()
        except Exception as frames_exc:
            if propagate_enum_errors:
                raise
            if strict:
                reraise_if_disposed(frames_exc, uno_disposal_message(frames_exc), object_type="Desktop")
            return
        for idx in range(count):
            try:
                frame = frames.getByIndex(idx)
                controller = frame.getController()
                raw_model = controller.getModel() if controller is not None else None
            except Exception as frame_exc:
                log.debug("%s frame %d error: %s", label, idx, type(frame_exc).__name__)
                continue
            if raw_model is None:
                continue
            model = _usable_open_model(raw_model, strict=strict, label=label)
            if model is not None and not any(uno_same(prev, model) for prev in seen):
                yield model


@main_thread_only
def resolve_document_by_url(ctx: Any, url: Any) -> tuple[Any, str | None]:
    """Resolve an open document by URL or RuntimeUID (registered scratch documents excluded). Must be called on the UNO main thread.

    ``url`` may be a document URL or a ``RuntimeUID`` (as returned by
    ``document_list_open``); the RuntimeUID also matches unsaved/untitled
    documents that have no URL yet. A ``file:`` URL also matches an open
    document that is the same file on disk, and an exact URL or uid match wins.
    Returns (doc, doc_type) or (None, None) if not found.
    doc_type is one of 'writer', 'calc', 'draw', or 'unknown'.
    """
    if not url or not str(url).strip():
        return (None, None)
    # Bundle boundary: LibreHarper ships uno_context.py without doc_type.py.
    from plugin.framework import doc_type as _doc_type

    def resolved(model: Any) -> tuple[Any, str]:
        return (_guard_returned_uno(model), _doc_type.doc_type_family_label(_doc_type.get_document_type(model)))

    target = _doc_identity_url(url)
    try:
        desktop = get_desktop(ctx)
        if desktop is None:
            return (None, None)
        others: list[tuple[Any, Any]] = []
        for model in iter_open_models(desktop):
            try:
                model_url = model.getURL()
                doc_url = _doc_identity_url(model_url)
                uid = get_runtime_uid(model)
                if (doc_url and doc_url == target) or (uid and uid == target):
                    return resolved(model)
                others.append((model, model_url))
            except Exception as e:
                # One dead window must not hide the rest of the desktop.
                log.debug("resolve_document_by_url element error: %s", type(e).__name__)
                continue
        # A symlink, a hard link or different letter case can name an open file with another
        # URL. LibreOffice writes through links (IsFileMovable in sfx2/source/doc/docfile.cxx).
        target_stat = _file_stat(url)
        if target_stat is not None:
            for model, model_url in others:
                model_stat = _file_stat(model_url)
                if model_stat is not None and os.path.samestat(model_stat, target_stat):
                    return resolved(model)
    except Exception as e:
        reraise_if_disposed(e, uno_disposal_message(e), object_type="Desktop")
        log.exception("resolve_document_by_url enumeration error")
    return (None, None)


@main_thread_only
def get_document_from_frame(frame: Any) -> Any:
    """Get the document model strictly from the frame controller.

    This is the preferred path for sidebar panels to ensure we resolve
    the document bound to the active window rather than relying on Desktop.
    """
    if frame is None:
        return None

    with suppress_disposed("resolve document from frame", logger=log):
        controller = frame.getController()
        if controller is None:
            return None
        model = controller.getModel()
        if model is not None:
            return _guard_returned_uno(model)
    return None


def document_id_for_frame(frame: Any) -> str:
    """RuntimeUID of the model on *frame*, or ``""``.

    The id comes from the frame's controller. ``getCurrentComponent()`` is a
    different window when focus has moved.
    """
    if frame is None:
        return ""
    if not main.is_current():
        return ""
    model = get_document_from_frame(frame)
    if model is None:
        return ""
    return get_runtime_uid(model)


def create_property_value(name: str, value: Any) -> Any:
    """Create a ``com.sun.star.beans.PropertyValue``."""
    p = cast("Any", uno.createUnoStruct("com.sun.star.beans.PropertyValue"))
    p.Name = name
    p.Value = value
    return p


def parse_uno_locale(tag: str) -> Any:
    """Parse a BCP-47-style tag into a com.sun.star.lang.Locale struct."""
    clean = tag.strip()
    parts = clean.split("-")
    loc = cast("Any", uno.createUnoStruct("com.sun.star.lang.Locale"))
    # Plain language or language-REGION (REGION = two ASCII letters) is stored as Language/Country;
    # any other tag (es-419, zh-Hant, three or more subtags) is stored as Language="qlt", Variant=tag,
    # matching LanguageTagImpl::convertBcp47ToLocale (i18nlangtag/source/languagetag/languagetag.cxx).
    if len(parts) == 1 or (len(parts) == 2 and len(parts[1]) == 2 and parts[1].isascii() and parts[1].isalpha()):
        loc.Language = parts[0]
        loc.Country = parts[1] if len(parts) == 2 else ""
        loc.Variant = ""
        return loc
    loc.Language = "qlt"
    loc.Country = ""
    loc.Variant = clean
    return loc


def uno_any(type_name: str, value: Any) -> Any:
    """Return ``uno.Any(type_name, value)``, a value carrying an explicit UNO type.

    PyUNO accepts a ``uno.Any`` only as a ``uno.invoke`` argument or an add-in
    return value. The ``uno`` stubs do not declare ``Any``, so this is the one
    place that casts the module to reach it.
    """
    return cast("Any", uno).Any(type_name, value)


def supports_service(obj: Any, name: str) -> bool:
    """True when UNO object *obj* reports service *name*.

    Real PyUNO returns a Python ``bool`` for ``sal_Bool`` (``Runtime::any2PyObject``,
    ``TypeClass_BOOLEAN``, ``pyuno/source/module/pyuno_runtime.cxx``); ``is True``
    keeps a pytest ``MagicMock`` answer from counting as a match. ``None``, an
    object without ``supportsService`` and any other failure give False; a
    disposed document re-raises as ``DocumentDisposedError``.
    """
    return uno_read(lambda: obj.supportsService(name) is True, False)


def property_arg(args: Any, name: str) -> Any:
    """Extract PropertyValue from args by Name."""
    for pv in args or ():
        if pv.Name == name:
            return pv.Value
    return None


def execute_dispatch(ctx: Any, controller: Any, command: str, args: tuple[Any, ...] = ()) -> Any:
    """Run one ``.uno:`` command on the controller's frame through DispatchHelper and return its result.

    ``args`` is a tuple of ``com.sun.star.beans.PropertyValue`` passed to ``executeDispatch``.
    Returns an empty Any (None) when no dispatcher handled it
    (``framework/source/services/dispatchhelper.cxx DispatchHelper::executeDispatch``).
    ``tracking_manage`` reads that on Calc.
    """
    return _create_service(ctx, "com.sun.star.frame.DispatchHelper").executeDispatch(
        controller.getFrame(), command, "", 0, args
    )


def reset_lo_version_for_tests() -> None:
    """Drop the cached LibreOffice version (for unit tests)."""
    global _lo_version
    _lo_version = _LO_VERSION_UNSET


def _parse_lo_version(raw: Any) -> tuple[int, int] | None:
    if raw is None:
        return None
    parts = str(raw).strip().split(".")
    if len(parts) < 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def lo_version(ctx: Any | None = None) -> tuple[int, int] | None:
    """Return the running LibreOffice ``(major, minor)`` version, cached per process."""
    global _lo_version
    if _lo_version is not _LO_VERSION_UNSET:
        return _lo_version
    resolved_ctx = ctx if ctx is not None else get_ctx()
    smgr = get_service_manager(resolved_ctx)
    if smgr is None:
        # Context may not be ready during early bootstrap or in unit tests; retry later.
        return None

    def _read() -> tuple[int, int] | None:
        provider = smgr.createInstanceWithContext("com.sun.star.configuration.ConfigurationProvider", resolved_ctx)
        if provider is None:
            return None
        node = create_property_value("nodepath", "/org.openoffice.Setup/Product")
        ca = provider.createInstanceWithArguments("com.sun.star.configuration.ConfigurationAccess", (node,))
        if ca is None:
            return None
        return _parse_lo_version(ca.getPropertyValue("ooSetupVersion"))

    parsed = best_effort(_read, "lo_version: ooSetupVersion unreadable", None)
    _lo_version = parsed
    return parsed


def lo_version_below(major: int, minor: int) -> bool:
    """True when the running LibreOffice version is known and older than ``(major, minor)``."""
    ver = lo_version()
    return ver is not None and ver < (major, minor)
