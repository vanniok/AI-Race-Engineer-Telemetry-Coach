# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Build system-SAPI-only EXE and collect dependency license material."""
from pathlib import Path
import os
import shutil
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]
def main():
    if sys.platform!='win32':raise RuntimeError('Build on Windows')
    if sys.version_info[:3]!=(3,14,3):raise RuntimeError('Pinned build license material targets CPython 3.14.3; update it before building with another version')
    out=ROOT/'release';work=ROOT/'work/build';work.mkdir(parents=True,exist_ok=True)
    subprocess.run([sys.executable,'-B','-m','PyInstaller','--noconfirm','--distpath',str(out),
                    '--workpath',str(work),str(ROOT/'MilyunRacingCoach.spec')],cwd=ROOT,check=True)
    folder=out/'MilyunRacingCoach'
    for name in ['voice_packs','LICENSE','NOTICE','THIRD_PARTY_NOTICES.md']:
        source=ROOT/name;target=folder/name
        if source.is_dir():shutil.copytree(source,target,dirs_exist_ok=True)
        else:shutil.copy2(source,target)
    for name in ['coaching_rules.json','brake_cue_rules.json']:shutil.copy2(ROOT/name,folder/name)
    subprocess.run([sys.executable,'-I','-S',str(ROOT/'tools/package_notices.py'),str(folder),
                    '--site-packages',str(Path(sys.prefix)/'Lib/site-packages'),
                    '--python-license',str(ROOT/'packaging/licenses/CPython-3.14.3-LICENSE.txt'),
                    '--python-license-url','https://github.com/python/cpython/blob/v3.14.3/LICENSE'],cwd=ROOT,check=True)
    shutil.copytree(ROOT/'packaging/licenses',folder/'LICENSES/Python-Supplemental',dirs_exist_ok=True)
    print(folder)
    return 0
if __name__=='__main__':raise SystemExit(main())
