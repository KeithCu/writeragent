# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stand-in for ``python -m piper``. Writes a pretend sound to ``--output_file``."""

from __future__ import annotations

import sys

import voicebox


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    out_path = ""
    if "--output_file" in args:
        idx = args.index("--output_file")
        if idx + 1 < len(args):
            out_path = args[idx + 1]
    text = sys.stdin.read()
    if not out_path:
        return 1
    voicebox.synth_to_path("piper", text.strip(), out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
