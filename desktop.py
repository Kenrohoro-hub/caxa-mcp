"""Windows desktop entry. No agent, server, external spreadsheet or external Python."""
import os
from pathlib import Path
import sys

os.environ['CAXA_DESKTOP_XLSX']='local'
os.environ['CAXA_REPORT_PYTHON']=str(Path(sys.executable).with_name('python.exe'))
from caxa_mcp.desktop import main

if __name__=='__main__':
    raise SystemExit(main())
