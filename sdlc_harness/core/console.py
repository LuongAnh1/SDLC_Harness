"""Console output for the self-check tools agents run in their sessions."""

from __future__ import annotations

import sys


def utf8_console() -> None:
    """Print UTF-8 and never fail on a character (r5 P41): on a Windows console with a legacy code page the checker's
    message held `D:\\Dự án cá nhân\\...`, print() raised UnicodeEncodeError and the agent saw exit 1 with no output."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
