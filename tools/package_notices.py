# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Collect the selected Windows release's notices without importing dependencies.

Read package metadata/licenses only from this project's .venv. Output must be
inside this project's release/ or staging/. A separately supplied CPython
license must also be inside the project. No network access or application
imports are performed. Missing required license material gives exit status 2.
"""
from __future__ import annotations

import argparse
from email.parser import BytesParser
from email.policy import default
from pathlib import Path, PurePosixPath
import re
import sys


PROJECT = Path(__file__).resolve().parents[1]
SITE = PROJECT / ".venv" / "Lib" / "site-packages"
RUNTIME = (
    "numpy", "pandas", "pyirsdk", "PyYAML", "comtypes",
    "python-dateutil", "six", "tzdata",
)
BUILD_COMPONENTS = ("pyinstaller", "pyinstaller-hooks-contrib")
SOURCE_URLS = {
    "numpy": "https://github.com/numpy/numpy",
    "pandas": "https://github.com/pandas-dev/pandas",
    "pyirsdk": "https://github.com/kutu/pyirsdk",
    "pyyaml": "https://github.com/yaml/pyyaml",
    "comtypes": "https://github.com/enthought/comtypes",
    "python-dateutil": "https://github.com/dateutil/dateutil",
    "six": "https://github.com/benjaminp/six",
    "tzdata": "https://github.com/python/tzdata",
    "pyinstaller": "https://github.com/pyinstaller/pyinstaller",
    "pyinstaller-hooks-contrib": "https://github.com/pyinstaller/pyinstaller-hooks-contrib",
}
LICENSE_FALLBACKS = {
    "pyinstaller-hooks-contrib":
        "GPL-2.0-or-later (standard hooks); Apache-2.0 (runtime hooks)",
}


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def confined(path: Path, root: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError(f"Path is outside the permitted directory: {path}")
    return resolved


def output_directory(argument: str) -> Path:
    requested = Path(argument)
    destination = confined(
        requested if requested.is_absolute() else PROJECT / requested, PROJECT)
    allowed = [confined(PROJECT / name, PROJECT) for name in ("release", "staging")]
    if not any(destination.is_relative_to(root) for root in allowed):
        raise ValueError("Output must be inside this project's release/ or staging/.")
    return destination


def read_local(path: Path, root: Path) -> bytes:
    return confined(path, root).read_bytes()


def add_file(plan: dict[str, bytes], relative: str, content: bytes) -> None:
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Unsafe output filename: {relative}")
    if relative in plan and plan[relative] != content:
        raise ValueError(f"Conflicting notice filename: {relative}")
    plan[relative] = content


def metadata_for(name: str, site: Path):
    """Locate one exact distribution; do not consult global Python packages."""
    key = canonical(name)
    matches = []
    for directory in sorted(site.glob("*.dist-info")):
        # Check the filename first so unrelated METADATA is never opened.
        installed_name, separator, _version = directory.name[:-10].rpartition("-")
        if not separator or canonical(installed_name) != key:
            continue
        directory = confined(directory, site)
        metadata = BytesParser(policy=default).parsebytes(
            read_local(directory / "METADATA", site), headersonly=True)
        if canonical(str(metadata.get("Name", ""))) == key:
            matches.append((directory, metadata))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one local distribution for {name}; found {len(matches)}")
    return matches[0]


def distribution_notices(name: str, role: str, plan: dict[str, bytes],
                         problems: list[str], site: Path) -> list[str]:
    directory, metadata = metadata_for(name, site)
    key = canonical(name)
    version = str(metadata.get("Version", "UNKNOWN"))
    license_name = str(metadata.get("License-Expression") or metadata.get("License")
                       or LICENSE_FALLBACKS.get(key, "UNKNOWN"))
    license_name = " ".join(license_name.split())
    source = SOURCE_URLS.get(key, "")
    source = source or next((str(value).split(",", 1)[-1].strip()
                            for value in metadata.get_all("Project-URL", [])
                            if "source" in str(value).split(",", 1)[0].lower()), "")
    source = source or str(metadata.get("Home-page", ""))
    base = f"LICENSES/{key}"
    copied: list[str] = []
    candidates: set[Path] = set()
    licenses = directory / "licenses"
    if licenses.is_dir():
        # Copy only dist-info license material, never package tests/data/code.
        for path in licenses.rglob("*"):
            if path.is_file():
                candidates.add(path)
    for path in directory.iterdir():
        if path.is_file() and re.match(r"(?i)^(licen[cs]e|copying|notice|copyright)", path.name):
            candidates.add(path)

    for declaration in metadata.get_all("License-File", []):
        declared = PurePosixPath(str(declaration).replace("\\", "/"))
        if declared.is_absolute() or ".." in declared.parts:
            raise ValueError(f"Unsafe License-File in {name}: {declaration}")
        alternatives = (directory / "licenses" / Path(*declared.parts),
                        directory / Path(*declared.parts))
        existing = [path for path in alternatives if path.is_file()]
        if not existing:
            problems.append(f"{name}: declared license file is missing: {declaration}")
        candidates.update(existing)

    for path in sorted(candidates):
        relative = path.relative_to(directory).as_posix()
        target = f"{base}/{relative}"
        add_file(plan, target, read_local(path, site))
        copied.append(target)
    if not copied:
        problems.append(f"{name}: no license text is present in its local dist-info")

    record = [f"Name: {metadata.get('Name', name)}", f"Version: {version}",
              f"Role: {role}", f"License metadata: {license_name}", f"Source: {source}"]
    for requirement in metadata.get_all("Requires-Dist", []):
        # Optional extras are not part of the selected release dependency set.
        if "extra ==" not in str(requirement):
            record.append(f"Declared dependency: {requirement}")
    record.extend(["", "Preserved license files:", *copied, ""])
    add_file(plan, f"{base}/PACKAGE_NOTICE.txt", "\n".join(record).encode("utf-8"))
    return [f"{metadata.get('Name', name)} {version} [{role}]",
            f"  License metadata: {license_name}", f"  Source: {source}",
            f"  Full notices: {base}/", ""]


def python_notices(args, plan: dict[str, bytes], problems: list[str]) -> list[str]:
    version = ".".join(str(part) for part in sys.version_info[:3])
    source = args.python_license_url or f"https://github.com/python/cpython/blob/v{version}/LICENSE"
    if args.python_license:
        supplied = Path(args.python_license)
        candidates = [supplied if supplied.is_absolute() else PROJECT / supplied]
    else:
        candidates = [PROJECT / ".venv" / "LICENSE.txt", PROJECT / ".venv" / "LICENSE",
                      PROJECT / ".venv" / "Lib" / "LICENSE.txt"]
    copied = False
    for candidate in candidates:
        candidate = confined(candidate, PROJECT)
        if candidate.is_file():
            content = read_local(candidate, PROJECT)
            if not content.strip():
                problems.append("CPython: supplied runtime license is empty")
                break
            add_file(plan, "LICENSES/Python/LICENSE.txt", content)
            copied = True
            break
    if not copied:
        problems.append("CPython: runtime LICENSE is unavailable inside .venv; supply "
                        "--python-license with the matching official license saved inside the project")
    return [f"CPython {version} [embedded runtime]",
            "  License: PSF license agreement plus historical and bundled-component notices",
            f"  Official source: {source}",
            "  Full notices: LICENSES/Python/LICENSE.txt" if copied else "  Full notices: MISSING",
            "  Any separately redistributed CPython DLL dependencies must retain their notices.", ""]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", help="Release directory under project release/ or staging/")
    parser.add_argument("--python-license", help="Matching CPython LICENSE text saved inside the project")
    parser.add_argument("--python-license-url", help="Official provenance URL for that CPython license")
    parser.add_argument("--site-packages", type=Path, default=SITE,
                        help="Build distribution metadata directory inside the project")
    parser.add_argument("--extra-dist", action="append", default=[], metavar="NAME",
                        help="An additional distribution confirmed present in the frozen payload")
    args = parser.parse_args(argv)
    try:
        destination = output_directory(args.output)
        site = confined(args.site_packages, PROJECT)
        plan: dict[str, bytes] = {}
        problems: list[str] = []
        lines = ["THIRD PARTY NOTICES", "===================", "",
                 "Keep this file and the complete LICENSES directory with the portable application.",
                 "This inventory describes the selected Windows build. It was read from the",
                 "project-local build environment without importing the application or these dependencies.",
                 "Package metadata and the preserved license texts govern the components below.", ""]
        lines.extend(python_notices(args, plan, problems))
        selected = [(name, "runtime") for name in RUNTIME]
        selected.extend((name, "build tool / embedded loader or runtime hooks") for name in BUILD_COMPONENTS)
        seen = {canonical(name) for name, _role in selected}
        for name in args.extra_dist:
            if canonical(name) not in seen:
                selected.append((name, "additional component confirmed by payload audit"))
                seen.add(canonical(name))
        for name, role in selected:
            lines.extend(distribution_notices(name, role, plan, problems, site))

        lines.extend([
            "DISTRIBUTION NOTES", "------------------",
            "MIT and BSD components: retain copyright, license conditions, and disclaimers.",
            "Do not use contributor names to imply endorsement where the license prohibits it.",
            "NumPy: preserve the entire supplied license directory. Its wheel also identifies",
            "OpenBLAS, LAPACK, and GCC runtime code with the GCC Runtime Library Exception 3.1.",
            "The NumPy metadata expression alone does not describe every bundled binary notice.",
            "pandas: preserve its complete license directory, including embedded third party notices.",
            "python-dateutil: its supplied LICENSE states the BSD license applies to all code,",
            "including code also covered by Apache-2.0; both upstream texts are retained.",
            "tzdata: retain its LICENSE attribution and the complete Apache-2.0 text",
            "supplied in its licenses/LICENSE_APACHE file.",
            "PyInstaller: the preserved COPYING.txt contains GPL terms and the Bootloader",
            "Exception permitting combined executables; the runtime hooks use Apache-2.0.",
            "pyinstaller-hooks-contrib: runtime hooks use Apache-2.0; its standard build hooks",
            "are GPL-2.0-or-later. These notices do not mean all build tools ship as runtime code.",
            "Preserve applicable Apache attribution/NOTICE material and mark any modified files.",
            "This collection does not grant rights to game content, trademarks, local voices,",
            "credentials, user telemetry, or other third party material outside these packages.",
            "Windows SAPI voices are supplied by the user's Windows installation, not this release.", "",
        ])
        if problems:
            lines.extend(["INCOMPLETE - DO NOT DISTRIBUTE UNTIL RESOLVED", *problems, ""])
        add_file(plan, "THIRD_PARTY_NOTICES.txt", "\n".join(lines).encode("utf-8"))

        # Validate every target before creating directories or writing any content.
        targets = [(confined(destination / relative, destination), content)
                   for relative, content in plan.items()]
        destination.mkdir(parents=True, exist_ok=True)
        for target, content in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        print(f"Wrote {len(plan)} notice/source files to {destination.relative_to(PROJECT)}")
        for problem in problems:
            print(f"ERROR: {problem}", file=sys.stderr)
        return 2 if problems else 0
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
