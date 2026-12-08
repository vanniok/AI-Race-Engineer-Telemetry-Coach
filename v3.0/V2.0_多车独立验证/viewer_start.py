"""ASCII-only entry point for Windows CMD code-page compatibility."""
from pathlib import Path
import runpy

runpy.run_path(str(Path(__file__).resolve().parent / '\u67e5\u770b\u6570\u636e.py'), run_name='__main__')
