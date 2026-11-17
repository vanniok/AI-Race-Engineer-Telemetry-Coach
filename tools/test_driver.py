# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Machine-readable audit of unittest outcomes, including class-level skips."""
from pathlib import Path
import json
import sys
import unittest

sys.path.insert(0,str(Path.cwd()))
class Result(unittest.TextTestResult):
    def __init__(self,*args,**kwargs):super().__init__(*args,**kwargs);self.cases=[]
    def startTest(self,test):super().startTest(test);self.cases.append({'id':test.id(),'status':'running'})
    def addSuccess(self,test):super().addSuccess(test);self.cases[-1]['status']='passed'
    def addFailure(self,test,err):super().addFailure(test,err);self.cases[-1]['status']='failed'
    def addError(self,test,err):super().addError(test,err);self.cases[-1]['status']='error'
    def addSkip(self,test,reason):
        super().addSkip(test,reason)
        if not self.cases or self.cases[-1]['id']!=test.id():self.cases.append({'id':test.id(),'status':'skipped_class','reason':reason})
        else:self.cases[-1].update(status='skipped',reason=reason)
    def addSubTest(self,test,subtest,err):
        super().addSubTest(test,subtest,err)
        if err is not None:self.cases[-1]['status']='failed_subtest'

if __name__=='__main__':
    outcome=unittest.TextTestRunner(verbosity=2,resultclass=Result).run(unittest.defaultTestLoader.discover('tests'))
    Path(sys.argv[1]).write_text(json.dumps({'tests_run':outcome.testsRun,'failures':len(outcome.failures),
        'errors':len(outcome.errors),'skipped':len(outcome.skipped),'cases':outcome.cases},ensure_ascii=False,indent=2),encoding='utf-8')
    raise SystemExit(not outcome.wasSuccessful())
