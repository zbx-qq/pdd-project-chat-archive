"""Start the local H5 workbench using the project's Python environment."""
import sys
from pdd_tool.web_server import main

if __name__=='__main__':
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')
    raise SystemExit(main())
