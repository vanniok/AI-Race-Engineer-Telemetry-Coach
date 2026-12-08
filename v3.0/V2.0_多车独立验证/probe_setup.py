"""Locate the Steam installation of AC and deploy only the two V2 app files."""
import hashlib
import os
from pathlib import Path
import re
import tempfile
import winreg


PACKAGE = Path(__file__).resolve().parent / 'V2LuaProbe'
PREVIOUS = {
    'V2LuaProbe.lua': '631e6ad6f7482045e845adb9966dea7cefc5208f9ac95ca73b70dc7cfe777357',
    'manifest.ini': '6dbf1ddc6fa1d79488321989834e16b51573856e519707facaf0f377ce59d585',
}


def registry_path(hive, key, name):
    try:
        with winreg.OpenKey(hive, key) as entry:
            value = winreg.QueryValueEx(entry, name)[0]
            return Path(value) if value else None
    except OSError:
        return None


def game_locations():
    override = os.getenv('V2_AC_ROOT')
    if override:
        yield Path(override)
        return
    uninstall = r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Steam App 244210'
    for base in (uninstall, uninstall.replace('SOFTWARE', r'SOFTWARE\WOW6432Node')):
        direct = registry_path(winreg.HKEY_LOCAL_MACHINE, base, 'InstallLocation')
        if direct:
            yield direct
    steam_paths = (
        registry_path(winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam', 'SteamPath'),
        registry_path(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Valve\Steam', 'InstallPath'),
        Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')) / 'Steam',
    )
    for steam in dict.fromkeys(steam_paths):
        if steam is None:
            continue
        yield steam / 'steamapps/common/assettocorsa'
        try:
            libraries = (steam / 'steamapps/libraryfolders.vdf').read_text(encoding='utf-8-sig')
        except (OSError, UnicodeError):
            continue
        for path in re.findall(r'^\s*"(?:path|\d+)"\s+"([^"]+)"', libraries, re.MULTILINE):
            library = Path(path.replace('\\\\', '\\'))
            if library.is_absolute():
                yield library / 'steamapps/common/assettocorsa'


def atomic_write(path, contents):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        temp = Path(staged.name)
    try:
        temp.write_bytes(contents)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def deploy(game):
    if not game:
        raise ValueError('找不到 AC，请将 V2_AC_ROOT 环境变量设为包含 acs.exe 的游戏目录，再重试。')
    game = game.resolve()
    if not (game / 'extension').is_dir() or not (game / 'dwrite.dll').is_file():
        raise ValueError('找不到 CSP 安装，请先用 Content Manager 在此 AC 目录安装并启用 CSP。')
    version = '未知'
    try:
        with (game / 'extension/installed.log').open(encoding='utf-8-sig', errors='replace') as stream:
            for _, line in zip(range(12), stream):
                if line.startswith('version:'):
                    version = line.partition(':')[2].strip()
                    break
    except OSError:
        pass
    folder = game / 'apps/lua/V2LuaProbe'
    if not folder.resolve().is_relative_to(game):
        raise ValueError('游戏插件路径重定向到 AC 目录外，请检查安装目录。')
    changes = []
    for name, previous in PREVIOUS.items():
        dest = folder / name
        if dest.is_symlink():
            raise ValueError(f'请检查插件目录中的链接文件 {name}。')
        wanted = (PACKAGE / name).read_bytes()
        old = dest.read_bytes() if dest.exists() else None
        if old == wanted:
            continue
        supported = {previous}
        if name == 'V2LuaProbe.lua':
            supported.add('abe63aca202815ed6a0e2cdec2eb90dd703a643afbbb22a1ed79ed309eb8c2a1')
            supported.add('eb56cec094dd0c5b41d997b60659be94b7d6e04ba494d61d81954128cf8e6508')
            supported.add('cb9777e9e014c2538818c32626cdb828470cf25baf93ae970a42109a112bd2f6')
            supported.add('38b58e3f371b6ceb15a40feac2f25f8ea9aee189e2e5b8c74e068318f57da234')
            supported.add('353d2bea6131d095b3ecc3b3f364173ac309d4345176cae2e01727c317d95aea')
            supported.add('d87d2428c813409cd55daa48871c80977129ce55dd10c6348653328b07d9c0ff')
            supported.add('64d21580c5c091bc22bb7da9b2cae34da6cf47e1f9f7abbfc1f2c30fedf1f0db')
            supported.add('feb02f1db1294da1ef1607f7e865f3866505a4c2de739b802100557c040ed89b')
            supported.add('866dac1188d819cd0d40ff1c8ee90fa69862bc964923c880fcdee7d853fc428a')
            supported.add('f4a8b417c95f59dfde755d817d728656d72309f9d03b27435c0bd67faa6cc22c')
            supported.add('6933ef5ed8dc8ba326f00e2c8e46e7af62c69f7922f0fdd18b9587668553c89a')
        if old is not None and hashlib.sha256(old).hexdigest() not in supported:
            raise ValueError(f'游戏里的 {name} 含其他版本或本地修改。请备份并移走该 V2LuaProbe 文件夹后重试。')
        changes.append((dest, old, wanted))
    if changes:
        folder.mkdir(parents=True, exist_ok=True)
        applied = []
        try:
            for dest, old, wanted in changes:
                atomic_write(dest, wanted)
                applied.append((dest, old))
        except OSError:
            for dest, old in reversed(applied):
                if old is None:
                    dest.unlink(missing_ok=True)
                else:
                    atomic_write(dest, old)
            raise
    return {'ok': True, 'version': version, 'game': str(game), 'changed': bool(changes),
            'message': '插件已部署。如果 AC 正在运行，请退出本场并重新启动 AC。' if changes else '游戏插件已就绪。'}


def prepare():
    try:
        game = next((p for p in game_locations() if (p / 'acs.exe').is_file()), None)
        return deploy(game)
    except (OSError, ValueError) as exc:
        return {'ok': False, 'message': f'插件部署未完成。{exc}'}
