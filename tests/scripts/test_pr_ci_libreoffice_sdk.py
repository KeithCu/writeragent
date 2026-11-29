"""CI LibreOffice install step checks for Ubuntu and macOS workflows.

Ubuntu PR CI must ship ``unoidl-write`` so ``make rdb-core`` can run
(``libreoffice-dev``, not the ``libreoffice`` metapackage). macOS PR CI and
release verification must go through ``scripts/ci_macos_install_libreoffice.sh``,
which checks the TDF GPG signature and fails hard.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "pr-ci.yml"
_RELEASE_VERIFY = _REPO_ROOT / ".github" / "workflows" / "release-verify.yml"
_MACOS_INSTALL_SCRIPT = _REPO_ROOT / "scripts" / "ci_macos_install_libreoffice.sh"
_FIXTURE_ASC = (
    _REPO_ROOT / "tests" / "fixtures" / "ci" / "LibreOffice_26.8.3_MacOS_aarch64.dmg.asc"
)
_UBUNTU_LO_APT_ACTION = (
    _REPO_ROOT / ".github" / "actions" / "ubuntu-libreoffice-apt" / "action.yml"
)
_COMPOSITE_ACTION = "./.github/actions/ubuntu-libreoffice-apt"


def _ubuntu_lo_apt_pkgs_from_action() -> tuple[str, str]:
    """Return (pkgs= cache-key list, apt-get install package list)."""
    data = yaml.safe_load(_UBUNTU_LO_APT_ACTION.read_text(encoding="utf-8"))
    steps = data["runs"]["steps"]
    cache_run = steps[0]["run"]
    install_run = next(
        step["run"] for step in steps if step.get("name") == "apt-get install LibreOffice"
    )
    pkgs_assign = re.search(r'pkgs="([^"]*)"', cache_run)
    assert pkgs_assign is not None, "lo_cache_key step must set pkgs= for apt cache hash"
    apt_install = re.search(
        r"apt-get install -y (.+?); then",
        install_run,
        re.DOTALL,
    )
    assert apt_install is not None, "apt-get install step must list Ubuntu LO packages"
    return pkgs_assign.group(1), apt_install.group(1).strip()


def _linux_jobs_use_ubuntu_lo_composite(workflow_path: Path) -> None:
    data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    jobs = data.get("jobs") or {}
    for job_id, job in jobs.items():
        steps = job.get("steps") or []
        # Jobs that never check out the repo run no LibreOffice.
        if not any(str(step.get("uses", "")).startswith("actions/checkout@") for step in steps):
            continue
        linux_lo_steps = [
            step
            for step in steps
            if step.get("uses") == _COMPOSITE_ACTION
            and step.get("if") == "runner.os == 'Linux'"
        ]
        assert linux_lo_steps, (
            f"{workflow_path.name} job {job_id!r} must install LibreOffice via "
            f"{_COMPOSITE_ACTION} when runner.os is Linux"
        )


def test_ubuntu_ci_installs_libreoffice_dev_for_rdb_core() -> None:
    cache_pkgs, install_pkgs = _ubuntu_lo_apt_pkgs_from_action()
    assert "libreoffice-dev" in cache_pkgs.split()
    assert "libreoffice-dev" in install_pkgs.split()
    assert cache_pkgs.split() == install_pkgs.split()
    _linux_jobs_use_ubuntu_lo_composite(_WORKFLOW)
    _linux_jobs_use_ubuntu_lo_composite(_RELEASE_VERIFY)


def test_ubuntu_lo_cache_uses_v6_and_only_seeds_on_master() -> None:
    data = yaml.safe_load(_UBUNTU_LO_APT_ACTION.read_text(encoding="utf-8"))
    steps = data["runs"]["steps"]
    restore_step = next(s for s in steps if s.get("name") == "Restore LibreOffice .deb cache")
    save_step = next(s for s in steps if s.get("name") == "Save LibreOffice .deb cache")
    assert restore_step["uses"] == "actions/cache/restore@v6"
    assert save_step["uses"] == "actions/cache/save@v6"
    assert (
        save_step["if"]
        == "steps.lo_cache.outputs.cache-hit != 'true' && github.ref == 'refs/heads/master'"
    )

    for yml_path in (_REPO_ROOT / ".github").rglob("*.yml"):
        assert "actions/cache@v4" not in yml_path.read_text(encoding="utf-8"), yml_path


@pytest.mark.skipif(sys.platform == "win32", reason="requires bash and POSIX executable stub")
def test_macos_libreoffice_install_steps_use_one_script_and_fail_hard(
    tmp_path: Path,
) -> None:
    """GHA 46200092291 / 46200149504 / 46218693140: macOS install must use one script and fail hard."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    brew_stub = stub_dir / "brew"
    brew_stub.write_text(
        '#!/bin/sh\ncase " $* " in\n  *" libreoffice "*) exit 1 ;;\nesac\nexit 0\n',
        encoding="utf-8",
    )
    brew_stub.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
    env["GITHUB_PATH"] = str(tmp_path / "ghpath")
    env["RUNNER_TEMP"] = str(tmp_path)

    for workflow_path in (_WORKFLOW, _RELEASE_VERIFY):
        data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        macos_steps = [
            (job_id, step)
            for job_id, job in (data.get("jobs") or {}).items()
            for step in (job.get("steps") or [])
            if step.get("if") == "runner.os == 'macOS'"
        ]
        assert macos_steps, f"{workflow_path.name} has no macOS LibreOffice install steps"
        for job_id, step in macos_steps:
            run_script = step["run"]
            assert "bash scripts/ci_macos_install_libreoffice.sh" in run_script
            assert "brew install --cask libreoffice" not in run_script
            assert "brew fetch" not in run_script
            result = subprocess.run(
                ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", run_script],
                cwd=_REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode != 0, (
                f"{workflow_path.name} job {job_id!r} step {step.get('name')!r} "
                "must fail when `brew info --cask libreoffice` fails"
            )


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("gpg") is None,
    reason="requires bash, POSIX executable stubs, and gpg",
)
@pytest.mark.parametrize("mode", ["bad_signature", "missing_signature"])
def test_macos_libreoffice_install_refuses_unsigned_dmg(
    tmp_path: Path,
    mode: str,
) -> None:
    """Reject a tampered DMG or missing detached signature before mounting or copying."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    calls_log = tmp_path / "calls.log"
    curl_urls_log = tmp_path / "curl_urls.log"
    mirror_url = "https://mirror.example/LibreOffice_26.8.3_MacOS_aarch64.dmg"

    brew_stub = stub_dir / "brew"
    brew_stub.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' \'{"casks":[{"url":"https://redirect.example/LibreOffice_26.8.3_MacOS_aarch64.dmg"}]}\'\n',
        encoding="utf-8",
    )
    brew_stub.chmod(0o755)

    curl_stub = stub_dir / "curl"
    curl_stub.write_text(
        f"#!{sys.executable}\n"
        "import shutil, sys\n"
        "from pathlib import Path\n"
        "out = None\n"
        "write_out = False\n"
        "url = None\n"
        "args = iter(sys.argv[1:])\n"
        "for arg in args:\n"
        "    if arg == '-o':\n"
        "        out = Path(next(args))\n"
        "    elif arg == '-w':\n"
        "        next(args)\n"
        "        write_out = True\n"
        "    elif arg == '--retry':\n"
        "        next(args)\n"
        "    elif not arg.startswith('-'):\n"
        "        url = arg\n"
        f"with open({str(curl_urls_log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{url}\\n')\n"
        "if url.endswith('.dmg'):\n"
        "    out.write_bytes(b'not-a-valid-dmg')\n"
        "    if write_out:\n"
        f"        sys.stdout.write({mirror_url!r})\n"
        "elif url.endswith('.asc'):\n"
        f"    if {mode!r} == 'missing_signature':\n"
        "        sys.exit(22)\n"
        f"    shutil.copyfile({str(_FIXTURE_ASC)!r}, out)\n",
        encoding="utf-8",
    )
    curl_stub.chmod(0o755)

    for tool in ("hdiutil", "ditto"):
        tool_stub = stub_dir / tool
        tool_stub.write_text(
            f'#!/bin/sh\nprintf \'%s\\n\' "{tool} $*" >> "{calls_log}"\nexit 0\n',
            encoding="utf-8",
        )
        tool_stub.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
    env["GITHUB_PATH"] = str(tmp_path / "ghpath")

    # Keep RUNNER_TEMP short so GnuPG's macOS homedir sockets stay under the
    # 104-byte sun_path limit.
    with tempfile.TemporaryDirectory(prefix="wa", dir="/tmp") as short_tmp:
        env["RUNNER_TEMP"] = short_tmp
        result = subprocess.run(
            ["bash", str(_MACOS_INSTALL_SCRIPT)],
            cwd=_REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    assert result.returncode != 0
    assert not calls_log.exists(), "hdiutil/ditto must not run when verification fails"
    assert f"{mirror_url}.asc" in curl_urls_log.read_text(encoding="utf-8").splitlines()
    if mode == "bad_signature":
        assert "BAD signature" in result.stderr
