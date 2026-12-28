# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""LibrePy and LibreHarper load together in one LibreOffice profile."""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import lo_kill, lo_paths, lo_profile

PROJECT_ROOT = Path(__file__).resolve().parents[2]
needs_lo = pytest.mark.skipif(
    lo_paths.find("unopkg") is None or lo_paths.find("soffice") is None or lo_paths.find_lo_python() is None,
    reason="LibreOffice not installed",
)

_CLIENT = r"""
import sys
import time
import uno
from com.sun.star.connection import NoConnectException

accept = sys.argv[1]
local = uno.getComponentContext()
resolver = local.ServiceManager.createInstanceWithContext(
    "com.sun.star.bridge.UnoUrlResolver", local
)
url = "uno:%sStarOffice.ComponentContext" % accept
ctx = None
last = None
for _idx in range(40):
    try:
        ctx = resolver.resolve(url)
        break
    except NoConnectException as exc:
        last = exc
        time.sleep(0.25)
if ctx is None:
    raise SystemExit("could not connect: %s" % last)
smgr = ctx.ServiceManager
pyfn = smgr.createInstanceWithContext("org.extension.writeragent.PythonFunction", ctx)
harper = smgr.createInstanceWithContext(
    "org.extension.libreharper.comp.pyuno.HarperProofreader", ctx
)
if pyfn is None:
    raise SystemExit("PythonFunction missing")
if harper is None:
    raise SystemExit("HarperProofreader missing")
print("ok")
"""


def _build_oxt(script: str, output: Path) -> Path:
    subprocess.run(
        [sys.executable, str(PROJECT_ROOT / script), "--output", str(output)],
        cwd=str(PROJECT_ROOT),
        check=True,
    )
    if not output.is_file():
        raise AssertionError("%s was not built" % output)
    return output


def _add_oxt(oxt: Path, profile: Path) -> None:
    unopkg = lo_paths.find("unopkg")
    assert unopkg is not None
    url = lo_paths.profile_url(profile)
    env = {k: v for k, v in os.environ.items() if k not in lo_paths.VENV_ENV_KEYS}
    kept, _removed = lo_paths.path_without_venv_bins(env.get("PATH", ""))
    env["PATH"] = kept
    proc = subprocess.run(
        [str(unopkg), "add", "-f", "-env:UserInstallation=" + url, str(oxt.resolve())],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stdout + proc.stderr)


@pytest.mark.nightly
@pytest.mark.integration
@needs_lo
def test_librepy_and_libreharper_create_components_in_one_profile(tmp_path: Path) -> None:
    librepy_oxt = _build_oxt("scripts/build_librepy_oxt.py", tmp_path / "LibrePy.oxt")
    harper_oxt = _build_oxt("scripts/build_libreharper_oxt.py", tmp_path / "LibreHarper.oxt")

    profile = tmp_path / "profile"
    lo_profile.seed(librepy_oxt, profile)
    _add_oxt(harper_oxt, profile)

    soffice = lo_paths.find("soffice")
    lo_python = lo_paths.find_lo_python()
    assert soffice is not None and lo_python is not None

    pipe_name = "uno" + secrets.token_hex(8)
    accept = "pipe,name=%s;urp;" % pipe_name
    url = lo_paths.profile_url(profile)
    env = {k: v for k, v in os.environ.items() if k not in lo_paths.VENV_ENV_KEYS}
    kept, _removed = lo_paths.path_without_venv_bins(env.get("PATH", ""))
    env["PATH"] = kept
    proc = subprocess.Popen(
        [
            str(soffice),
            "--headless",
            "--nologo",
            "--nodefault",
            "--norestore",
            "--nofirststartwizard",
            "--nocrashreport",
            "-env:UserInstallation=" + url,
            "--accept=%s" % accept,
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        result = subprocess.run(
            [str(lo_python), "-c", _CLIENT, accept],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        office_err = ""
        if proc.poll() is not None:
            _out, office_err = proc.communicate(timeout=5)
        assert result.returncode == 0, (result.stderr or result.stdout) + office_err
        assert "ok" in result.stdout
    finally:
        lo_kill.kill(lo_kill.office_pids(url))
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=15)
