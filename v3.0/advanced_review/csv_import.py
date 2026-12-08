"""Read a complete coordinate CSV or the project's original six-channel export."""
import csv
from dataclasses import dataclass, replace
from hashlib import sha256
from io import StringIO
import json
import math
from pathlib import Path

from .analysis import complete_coverage
from .model import Identity, Sample, compatible


MAGIC = "#MILYUN_RACING_COACH_TELEMETRY_CSV"
MAX_BYTES = 32 * 1024 * 1024
CHANNELS = {
    "t": ("t", "elapsed_time"), "p": ("p", "distance_pct"),
    "speed": ("speed",), "gas": ("gas", "throttle"),
    "brake": ("brake",), "steer": ("steer", "steering"),
}
LEGACY_UNITS = {
    "elapsed_time": {"s": 1, "ms": .001},
    "distance_pct": {"fraction": 1, "percent": .01},
    "speed": {"km/h": 1, "m/s": 3.6},
    "throttle": {"fraction": 1, "percent": .01},
    "brake": {"fraction": 1, "percent": .01},
    "steering": {"rad": 1, "deg": math.pi / 180},
}


@dataclass(frozen=True)
class ImportedReference:
    identity: Identity
    samples: list[Sample]
    lap_time: float
    source: str


def _number(value, label):
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}需要有效数值。") from exc
    if not math.isfinite(result):
        raise ValueError(f"{label}需要有限数值。")
    return result


def _envelope(text):
    first, _, rest = text.partition("\n")
    if not first.startswith(MAGIC):
        return text, None
    second, sep, body = rest.partition("\n")
    if first.rstrip("\r") != f"{MAGIC},1" or not sep or len(second) > 2 * 1024 * 1024:
        raise ValueError("项目 CSV 文件头损坏或版本不受支持。")
    prefix = '#metadata,"'
    second = second.rstrip("\r")
    if not second.startswith(prefix) or not second.endswith('"'):
        raise ValueError("项目 CSV 缺少遥测记录信息。")
    try:
        meta = json.loads(second[len(prefix):-1].replace('""', '"'))
        if meta["format_id"] != "milyun-racing-coach-telemetry" or meta["format_version"] != 1:
            raise ValueError("项目 CSV 版本不受支持。")
        if meta["telemetry_sha256"] != sha256(body.encode()).hexdigest():
            raise ValueError("项目 CSV 的逐点遥测校验失败。")
        record = meta["record"]
        if (record["game_id"] != "ac" or record["complete"] is not True or record["valid"] is not True
                or record["record_type"] != "completed_lap"):
            raise ValueError("项目 CSV 需要原版 AC 的有效完整圈。")
    except (KeyError, TypeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("项目 CSV 的记录信息损坏。") from exc
    return body, record


def read_reference(path, expected=None):
    path = Path(path)
    with path.open("rb") as fh:
        data = fh.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise ValueError("CSV 为空，或超过 32 MiB。")
    try:
        body, meta = _envelope(data.decode("utf-8-sig"))
    except UnicodeError as exc:
        raise ValueError("CSV 需要 UTF-8 编码。") from exc
    reader = csv.DictReader(StringIO(body), strict=True)
    try:
        header = reader.fieldnames or []
        fields = set(header)
        channel_map = {key: next((name for name in names if name in fields), None)
                       for key, names in CHANNELS.items()}
        missing = [key for key, name in channel_map.items() if name is None]
        if missing:
            raise ValueError("需要逐点遥测，缺少通道 " + "、".join(missing) + "。")
        if len(header) != len(fields):
            raise ValueError("CSV 存在重复列名。")
        scales = {key: 1 for key in CHANNELS}
        if meta is not None:
            try:
                track, _, layout = meta["track_name"].partition(" / ")
                identity = Identity(track, layout, meta["car_model"])
                stated = _number(meta["lap_time"], "圈时")
                scales = {key: LEGACY_UNITS[name][meta["units"][name]]
                          for key, name in channel_map.items()}
            except (KeyError, TypeError, AttributeError) as exc:
                raise ValueError("项目 CSV 缺少明确的身份或遥测单位。") from exc
        else:
            if not {"track_id", "layout_id", "car_id"} <= fields:
                raise ValueError("缺少赛道、布局或车型 ID（track_id、layout_id、car_id）。")
            identity, stated = None, None
        samples = []
        for row in reader:
            if None in row or any(v is None for v in row.values()):
                raise ValueError(f"CSV 第 {reader.line_num} 行列数不匹配。")
            if meta is None:
                row_id = Identity(row["track_id"], row["layout_id"], row["car_id"])
                if identity is not None and row_id != identity:
                    raise ValueError("基准 CSV 需要单一赛道、布局和车型。")
                identity = row_id
                if any(row.get(k, "1").strip().lower() not in ("1", "true") for k in ("valid", "complete")):
                    raise ValueError("基准 CSV 需要有效完整圈。")
                if row.get("lap_time"):
                    duration = _number(row["lap_time"], "圈时")
                    if stated is not None and stated != duration:
                        raise ValueError("CSV 存在多个圈速。")
                    stated = duration
            values = {key: _number(row[name], name) * scales[key] for key, name in channel_map.items()}
            if (values["t"] < 0 or values["speed"] < 0
                    or any(not 0 <= values[k] <= 1 for k in ("p", "gas", "brake"))):
                raise ValueError(f"CSV 第 {reader.line_num} 行的进度、时间、速度或踏板超出范围。")
            optional = {name: _number(row[name], name) if row.get(name) else None
                        for name in ("x", "y", "z", "heading")}
            samples.append(Sample(**values, **optional))
    except csv.Error as exc:
        raise ValueError("CSV 表格格式损坏。") from exc
    if not complete_coverage(samples) or samples[0].t > .5:
        raise ValueError("基准需要覆盖起终点、时间连续且进度无断跳的完整遥测。")
    if expected is not None and not compatible(identity, expected):
        raise ValueError("基准圈的赛道、布局或车型与当前 AC 会话不匹配。")
    duration = samples[-1].t
    if stated is not None:
        if stated <= 0 or abs(duration - stated) > max(.5, stated * .02):
            raise ValueError("CSV 声明圈速与遥测时间不一致。")
        duration = stated
    # The legacy exporter can stop just before the mathematical boundary.
    if samples[0].p > 0:
        samples[0] = replace(samples[0], p=0.)
    if samples[-1].p < 1:
        samples[-1] = replace(samples[-1], p=1.)
    return ImportedReference(identity, samples, duration, path.name)

