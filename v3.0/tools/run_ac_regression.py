# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Run public regressions in an isolated copy. Reports contain synthetic test outcomes."""
from pathlib import Path
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parents[1]
RADIO = "V2.0_多车独立验证"


def test_id(test):
    return unittest.TestCase.id(test) if isinstance(test, unittest.TestCase) else test.id()


class AuditResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.status = {}

    def addSuccess(self, test):
        super().addSuccess(test)
        self.status[test_id(test)] = "passed"

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.status[test_id(test)] = "skipped"

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.status[test_id(test)] = "failed"

    def addError(self, test, err):
        super().addError(test, err)
        self.status[test_id(test)] = "error"

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err:
            self.status[test_id(test)] = "failed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=PROJECT)
    parser.add_argument("--report", type=Path, default=PROJECT / "work/ac_regression.json")
    parser.add_argument("--suite", choices=("all", "desktop", "integration", "radio"), default="all")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    report = args.report.resolve()
    if args.worker:
        sys.path.insert(0, str(Path.cwd()))
        if args.suite == "desktop":
            suite = unittest.TestLoader().discover("tests")
        elif args.suite == "integration":
            suite = unittest.TestLoader().discover("integration_tests")
        elif args.suite == "radio":
            radio_dir = Path.cwd() / RADIO
            sys.path.insert(0, str(radio_dir))
            modules = ("自检", "自检_对手复盘", "自检_多车规则", "自检_后台插件", "自检_圈况", "自检_提示词")
            suite = unittest.TestLoader().loadTestsFromNames(modules)
        else:
            parser.error("A worker must run a single named suite.")
        result = unittest.TextTestRunner(verbosity=2, resultclass=AuditResult).run(suite)
        details = {"run": result.testsRun, "cases": result.status,
                   "skips": {test_id(test): reason for test, reason in result.skipped}}
        report.write_text(json.dumps(details, ensure_ascii=False, indent=2), encoding="utf-8")
        return int(not result.wasSuccessful())
    source = args.source.resolve()
    report.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ac-") as folder:
        temp = Path(folder)
        (temp / "work").mkdir()
        resources = ("*.py", "*.json", "Start_Desktop.cmd", "tests/*.py", "integration_tests/*.py", "single_coach/*.py", "advanced_review/*.py",
                     "tools/*.py", "voice_packs/*.json",
                     "packaging/default*.json", "packaging/default_voice_packs/*.json",
                     f"{RADIO}/*.py", f"{RADIO}/*.json", f"{RADIO}/*.ps1",
                     f"{RADIO}/spotter_vendor/*.lua", f"{RADIO}/V2LuaProbe/*.lua", f"{RADIO}/V2LuaProbe/*.ini")
        for pattern in resources:
            for path in source.glob(pattern):
                target = temp / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
        env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", OMP_NUM_THREADS="1",
                   OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")
        env.pop("PYTHONPATH", None)
        suites = ("desktop", "integration", "radio") if args.suite == "all" else (args.suite,)
        results = {}
        failed = False
        with report.with_suffix(".log").open("w", encoding="utf-8") as log:
            for name in suites:
                suite_root = source / RADIO if name == "radio" else source
                python = suite_root / ".venv/Scripts/python.exe"
                if not python.is_file():
                    message = f"Missing {name} environment. See README.md: {python}"
                    print(message, file=log, flush=True)
                    results[name] = {"run": 0, "error": message}
                    failed = True
                    continue
                part = temp / f"results-{name}.json"
                print(f"Running {name} regressions", file=log, flush=True)
                code = subprocess.call([str(python), "-B", "-W", "error", str(temp / "tools" / Path(__file__).name),
                                        "--worker", "--suite", name, "--report", str(part)],
                                       cwd=temp, env=env, stdout=log, stderr=subprocess.STDOUT)
                if part.is_file():
                    results[name] = json.loads(part.read_text(encoding="utf-8"))
                else:
                    results[name] = {"run": 0, "error": f"Worker exited without a report (exit {code})."}
                failed |= bool(code) or not part.is_file()
        report.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Detailed results:", report)
    print("Test output:", report.with_suffix(".log"))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
