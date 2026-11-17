# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Run source tests in a disposable copy without touching user telemetry."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
def main():
    reports=ROOT/'work/public-tests';reports.mkdir(parents=True,exist_ok=True)
    env={**os.environ,'PYTHONUTF8':'1','PYTHONDONTWRITEBYTECODE':'1','OMP_NUM_THREADS':'1','OPENBLAS_NUM_THREADS':'1','MKL_NUM_THREADS':'1'}
    with tempfile.TemporaryDirectory(prefix='racing-coach-test-') as tmp:
        target=Path(tmp)
        for pattern in ['*.py','*.json','*.cmd','*.spec','*.md','requirements*.txt','tests/*.py','tools/*.py','voice_packs/*.json','examples/*.json','packaging/**/*']:
            for source in ROOT.glob(pattern):
                if source.is_file():
                    out=target/source.relative_to(ROOT);out.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,out)
        (target/'work').mkdir(exist_ok=True)
        with (reports/'result.log').open('w',encoding='utf-8') as stream:
            result=subprocess.run([sys.executable,'-B','-W','error',str(target/'tools/test_driver.py'),str(reports/'result.json')],cwd=target,env=env,stdout=stream,stderr=subprocess.STDOUT)
        print((reports/'result.log').read_text(encoding='utf-8')[-2000:])
        print('Full report:',reports/'result.log')
        return result.returncode
if __name__=='__main__':raise SystemExit(main())
