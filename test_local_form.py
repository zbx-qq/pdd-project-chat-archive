"""Visible first-step rehearsal; uses the project's existing Chrome connection."""
import sys

from pdd_tool.local_form_test import main


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
