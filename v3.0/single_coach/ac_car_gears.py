"""Read the forward gear count from the installed AC car configuration."""

from pathlib import Path
import os
import re
from struct import error as StructError, unpack_from


def find_ac_cars() -> Path | None:
    override = os.environ.get("AC_SINGLE_COACH_GAME_ROOT")
    if override:
        return Path(override) / "content" / "cars"
    if os.name != "nt":
        return None
    import winreg

    uninstall = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Steam App 244210"
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, uninstall, 0,
                                winreg.KEY_QUERY_VALUE | view) as entry:
                root, _ = winreg.QueryValueEx(entry, "InstallLocation")
            if isinstance(root, str) and root.strip():
                cars = Path(root) / "content" / "cars"
                if cars.is_dir():
                    return cars
        except OSError:
            continue
    return None


def forward_gear_count(cars: Path, car: str) -> int | None:
    if re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", car) is None:
        return None
    directory = cars / car
    try:
        try:
            data = _packed_drivetrain(directory / "data.acd")
        except FileNotFoundError:
            with (directory / "data" / "drivetrain.ini").open("rb") as stream:
                data = stream.read(512 * 1024 + 1)
    except (OSError, StructError):
        return None
    if not data or len(data) > 512 * 1024:
        return None

    in_gears = False
    for raw_line in data.decode("utf-8-sig", errors="replace").splitlines():
        line = raw_line.split(";", 1)[0].split("#", 1)[0].strip()
        if line.startswith("["):
            in_gears = line.upper() == "[GEARS]"
        elif in_gears:
            name, separator, value = line.partition("=")
            if separator and name.strip().upper() == "COUNT":
                value = value.strip()
                if re.fullmatch(r"[0-9]{1,2}", value) and 1 <= int(value) <= 32:
                    return int(value)
                return None
    return None


def _packed_drivetrain(path: Path) -> bytes | None:
    with path.open("rb") as stream:
        archive = stream.read(16 * 1024 * 1024 + 1)
    if len(archive) > 16 * 1024 * 1024:
        return None
    offset = 8 if archive.startswith((-1111).to_bytes(4, "little", signed=True)) else 0
    while offset < len(archive):
        name_length, = unpack_from("<i", archive, offset)
        if not 1 <= name_length <= 255:
            return None
        offset += 4
        name = archive[offset:offset + name_length].lower()
        offset += name_length
        length, = unpack_from("<i", archive, offset)
        start = offset + 4
        offset = start + length * 4
        if length < 0 or offset > len(archive):
            return None
        if name == b"drivetrain.ini" and length <= 512 * 1024:
            key = _folder_key(path.parent.name)
            return bytes((byte - key[index % len(key)]) & 255
                         for index, byte in enumerate(archive[start:offset:4]))
    return None


def _folder_key(car: str) -> bytes:
    # Ordinary ACD folder key, adapted from openASC's asc-acd (MIT).
    # https://github.com/openASC-project/openASC/blob/main/crates/asc-acd/src/lib.rs
    chars = car.lower().encode("ascii")
    pair = triple = 0
    product, remainder, adjacent = 66, 171, 171
    for first, second in zip(chars[::2], chars[1::2]):
        pair = (pair * first - second) & 255
    for index in range(1, len(chars) - 3, 3):
        numerator = (triple * chars[index] + 2**31) % 2**32 - 2**31
        triple = int(numerator / (chars[index + 1] + 27)) - 27 - chars[index - 1]
    for index in range(1, len(chars) - 4, 4):
        product = ((chars[index] + 15) * product * (chars[index - 1] + 15) + 22) & 255
    even = chars[:-2:2]
    for char in even:
        remainder %= char
    for first, second in zip(chars, chars[1:]):
        adjacent = adjacent // first + second
    values = (sum(chars), pair, triple, 5763 - sum(chars[1:]), product,
              101 - sum(even), remainder, adjacent)
    return "-".join(str(value & 255) for value in values).encode("ascii")


# Copyright (c) 2026 openASC contributors
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
