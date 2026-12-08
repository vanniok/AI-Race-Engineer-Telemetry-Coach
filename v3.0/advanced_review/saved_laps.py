"""Read saved AC laps and manage the baselines used only by 3.0 review."""
from contextlib import closing, contextmanager
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from game_profiles import PROJECT_DIR, local_path
from surface_policy import KNOWN_SURFACES, surface_from_wetness
from .analysis import _runs, _window, analyze_lap, complete_coverage, prepare_corners, replay_windows
from .csv_import import read_reference
from .model import Identity, Sample
from .voice_lines import advice_text


def _identity(row):
    track, _, layout = row["track_name"].partition(" / ")
    return Identity(track, layout, row["car_model"])


def _summary(row):
    return dict(id=row["id"], number=row["lap_number"], duration=row["lap_time"], status="valid",
                surface=row["surface"], identity=asdict(_identity(row)))


def _track(samples):
    result = []
    for run in _runs(samples):
        for sample in run:
            if sample.x is not None and sample.z is not None:
                result.append(dict(p=sample.p, x=sample.x, z=sample.z))
            elif result and result[-1] is not None:
                result.append(None)
        if result and result[-1] is not None:
            result.append(None)
    return result


def _brake_history(reference, customer, corner, metrics):
    runs = dict(reference=_runs(reference), customer=_runs(customer))
    markers = {}
    for side, segments in runs.items():
        if metrics[side]["brake_start"] is not None:
            continue
        matching = [segment for segment in segments
                    if segment[0].p <= corner.start and segment[-1].p >= corner.end]
        if len(matching) != 1:
            continue
        onset = None
        for previous, sample in zip(matching[0], matching[0][1:]):
            if sample.p > corner.end:
                break
            if sample.brake < .08:
                onset = None
            elif previous.brake < .08:
                onset = sample
            if onset and onset.p < corner.start and sample.t - onset.t >= .12 - 1e-8:
                markers[side] = onset
        if side in markers and not _window(segments, markers[side].p, corner.end):
            del markers[side]
    if not markers:
        return None
    start = min(sample.p for sample in markers.values())
    paths = {side: [asdict(s) for s in _window(segments, start, corner.start) or [] if s.p < corner.start]
             for side, segments in runs.items()}
    return dict(paths=paths, markers={side: asdict(sample) for side, sample in markers.items()})


def _metric_rows(metrics):
    def display(key, value):
        if value is None:
            return "—"
        if key == "exit_speed":
            return f"{value:.1f} km/h"
        if key == "peak_steer":
            return f"{value * 57.295779513:.1f}°"
        return f"{value:.2%} 圈位"

    return [dict(label=label, **{side: display(key, values[key]) for side, values in metrics.items()})
            for key, label in (("brake_start", "刹车开始"), ("throttle_recovery", "油门恢复"),
                               ("exit_speed", "出口车速"), ("peak_steer", "峰值转向"))]


class SavedLapReview:
    def __init__(self, controller):
        self.controller = controller
        self.profile = controller.current_customer()
        self.customer = self.profile["nickname"]
        self.game = controller.selected_game
        self.reference_id = None
        self._cached = None
        self._csv_reference = None
        if self.profile.get("legacy") and controller._database_factory is None:
            # The host’s prepare_game_database can migrate or seed a legacy store.
            self.path = local_path(PROJECT_DIR / "data" / self.game / "telemetry.db")
        else:
            self.path = Path(controller._customer_database(self.game, self.profile))
        self.reference_dir = (
            self.path.with_suffix(".review")
            if controller._database_factory is not None
            else local_path(PROJECT_DIR / "data" / "customers" / self.profile["id"] / self.game / "advanced_review")
        )

    def valid_context(self):
        with self.controller._lock:
            return (not self.controller._deleting_customer
                    and self.controller.current_customer()["id"] == self.profile["id"]
                    and self.controller.selected_game == self.game)

    def _require_context(self):
        if not self.valid_context():
            raise ValueError("客户或游戏已切换，请重新打开进阶复盘。")

    @contextmanager
    def _read(self):
        self._require_context()
        if not self.path.is_file():
            yield None
        else:
            try:
                with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("BEGIN")
                    yield db
            except sqlite3.Error as exc:
                raise ValueError(f"无法读取已保存的圈：{exc}") from exc
        self._require_context()

    @staticmethod
    def _laps(db):
        if db is None:
            return []
        cols = {row["name"] for row in db.execute("PRAGMA table_info(laps)")}
        if not cols:
            return []
        wet = "track_wetness" if "track_wetness" in cols else "NULL"
        override = "surface_override" if "surface_override" in cols else "NULL"
        db.create_function("surface_from_wetness", 1, surface_from_wetness, deterministic=True)
        return list(db.execute(
            f"SELECT *, COALESCE({override}, surface_from_wetness({wet})) AS surface FROM laps ORDER BY id DESC"
        ))

    @staticmethod
    def _samples(db, lap_id):
        columns = {row["name"] for row in db.execute("PRAGMA table_info(telemetry_points)")}
        required = ("elapsed_time", "distance_pct", "speed", "throttle", "brake", "steering")
        if not set(required) <= columns:
            return []
        geometry = [name if name in columns else "NULL" for name in ("x", "y", "z", "heading")]
        projection = ", ".join((*required, *geometry))
        rows = db.execute(f"SELECT {projection} FROM telemetry_points WHERE lap_id=? ORDER BY sample_index",
                          (lap_id,))
        return [Sample(*row) for row in rows if row[0] is not None]

    def history(self):
        with self._read() as db:
            return [_summary(row) for row in self._laps(db)]

    def set_comparison(self, reference_id):
        self._require_context()
        self.reference_id = reference_id
        self._cached = None

    def _reference_path(self, identity):
        key = json.dumps(asdict(identity), sort_keys=True, ensure_ascii=False)
        return local_path(self.reference_dir / (sha256(key.encode("utf-8")).hexdigest() + ".json"))

    def _save_reference(self, identity, payload):
        path = self._reference_path(identity)
        with self.controller._lock:
            self._require_context()
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
                    temporary = Path(output.name)
                    json.dump(payload, output, ensure_ascii=False)
                temporary.replace(path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        self.set_comparison(None)

    def import_reference(self, path):
        self._require_context()
        imported = read_reference(path)
        self._save_reference(imported.identity, dict(
            kind="csv", label=imported.source, duration=imported.lap_time,
            samples=[asdict(sample) for sample in imported.samples],
        ))
        return imported

    def set_reference(self, lap_id):
        with self._read() as db:
            row = next((row for row in self._laps(db) if row["id"] == lap_id), None)
            samples = self._samples(db, lap_id) if row is not None else []
        if not complete_coverage(samples):
            raise ValueError("请选择遥测连续的有效完整圈作为基准。")
        self._save_reference(_identity(row), dict(kind="history", lap_id=lap_id))

    def _saved_reference(self, identity, laps):
        try:
            saved = json.loads(self._reference_path(identity).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(saved, dict) or saved.get("kind") not in ("csv", "history"):
            raise ValueError("复盘基准记录格式无效。")
        if saved["kind"] == "csv":
            return saved
        row = next((row for row in laps if row["id"] == saved.get("lap_id") and _identity(row) == identity), None)
        return dict(kind="history", label=f"历史圈 #{row['id']}", row=row) if row is not None else None

    def export_reference(self, reference_id, destination):
        import csv

        if reference_id == "csv":
            self._require_context()
            if self._csv_reference is None:
                raise ValueError("请选择包含已导入基准的复盘圈。")
            identity, duration, samples = self._csv_reference
        else:
            with self._read() as db:
                ref = next((row for row in self._laps(db) if row["id"] == reference_id), None)
                samples = self._samples(db, reference_id) if ref is not None else []
            if ref is not None:
                identity, duration = _identity(ref), ref["lap_time"]
        if not samples:
            raise ValueError("这个基准圈缺少可导出的时间采样。")
        fields = ("t", "p", "speed", "gas", "brake", "steer", "x", "y", "z", "heading")
        with Path(destination).open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(("track_id", "layout_id", "car_id", "lap_time", *fields))
            fixed = (identity.track, identity.layout, identity.car, duration)
            writer.writerows((*fixed, *(getattr(sample, field) for field in fields)) for sample in samples)

    def overview(self, lap_id, *, promote_faster=False):
        self._cached = None
        self._csv_reference = None
        with self._read() as db:
            laps = self._laps(db)
            own = next((row for row in laps if row["id"] == lap_id), None)
            if own is None:
                raise ValueError("所选历史圈已不可用。")
            eligible = [row for row in laps if row["id"] != lap_id
                        and (row["track_name"], row["car_model"]) == (own["track_name"], own["car_model"])]
            identity = _identity(own)
            preset = self._saved_reference(identity, laps)
            if self.reference_id == "auto" and preset is None:
                self.reference_id = None
            elif self.reference_id not in (None, "auto") and not any(row["id"] == self.reference_id for row in eligible):
                self.reference_id = None
            fixed = preset if self.reference_id is None else None
            if promote_faster and fixed is not None and fixed["kind"] == "history":
                previous = fixed["row"]
                faster = sorted(
                    (row for row in laps
                     if row["lap_time"] < previous["lap_time"]
                     and row["surface"] == previous["surface"]
                     and _identity(row) == identity),
                    key=lambda row: (row["lap_time"], row["id"]),
                )
                for row in faster:
                    samples = self._samples(db, row["id"])
                    if not complete_coverage(samples) or any(
                        None in (sample.x, sample.z, sample.heading) for sample in samples
                    ):
                        continue
                    self._save_reference(identity, dict(kind="history", lap_id=row["id"]))
                    preset = fixed = dict(kind="history", label=f"历史圈 #{row['id']}", row=row)
                    break
            imported = fixed is not None and fixed["kind"] == "csv"
            ref = fixed.get("row") if fixed else next((row for row in eligible if row["id"] == self.reference_id), None)
            if fixed is None and ref is None and own["surface"] in KNOWN_SURFACES:
                ref = min((row for row in eligible if row["surface"] == own["surface"]),
                          default=None, key=lambda row: (row["lap_time"], row["id"]))
            own_samples = self._samples(db, own["id"])
            ref_samples = self._samples(db, ref["id"]) if ref else []
        if imported:
            ref_samples = [Sample(**sample) for sample in fixed["samples"]]
            self._csv_reference = (identity, fixed["duration"], ref_samples)
        same_lap = ref is not None and ref["id"] == lap_id
        corners = prepare_corners(ref_samples or own_samples)
        analysis_reference = [] if same_lap else ref_samples
        comparisons = analyze_lap(analysis_reference, own_samples, corners)
        corner_rows = [{**asdict(corner), "delta": result["loss"]} for corner, result in zip(corners, comparisons)]
        self._cached = (lap_id, analysis_reference, own_samples, corners, comparisons, imported)
        track = _track(ref_samples)
        source = "基准实际走线"
        if not track:
            track, source = _track(own_samples), "客户实际走线"
        reference = None
        note = ""
        if imported:
            reference = dict(id="csv", duration=fixed["duration"], label="CSV · " + fixed["label"],
                             identity=asdict(identity))
            note = "已导入的基准仅用于本复盘。"
        elif ref:
            label = "固定基准" if fixed else ("手动对比" if self.reference_id not in (None, "auto") else "个人参考圈")
            reference = dict(id=ref["id"], duration=ref["lap_time"], label=f"{label} #{ref['id']}",
                             identity=asdict(_identity(ref)))
            if same_lap:
                note = "当前圈已设为基准，请选择另一客户圈开始对比。"
            elif own["surface"] not in KNOWN_SURFACES or own["surface"] != ref["surface"]:
                note = "两圈路面不同或未知，仅供本次复盘。"
        else:
            note = "没有同条件个人基准。可在同车型同布局历史中选择对比圈。"
        return dict(lap=_summary(own), reference=reference, note=note,
                    candidates=[_summary(row) for row in eligible], selected_reference=self.reference_id,
                    preset_label=preset["label"] if preset else None,
                    delta=own["lap_time"] - reference["duration"] if reference and not same_lap else None, focus=None,
                    corners=corner_rows, track=track, track_source=source)

    def detail(self, lap_id, corner_id):
        self._require_context()
        if self._cached is None or self._cached[0] != lap_id:
            self.overview(lap_id)
        _, reference, customer, corners, results, imported = self._cached
        corner, result = next((pair for pair in zip(corners, results) if pair[0].id == corner_id), (None, None))
        if corner is None:
            raise ValueError("所选圈没有这个弯段。")
        comparable = result["loss"] is not None
        return dict(
            **replay_windows(reference, customer, corner, resample_reference=imported),
            corner=dict(**asdict(corner), delta=result["loss"]),
            comparable=comparable, reason=result["reason"],
            reference_clock="csv" if imported else "legacy", customer_clock="legacy",
            advice=advice_text(result["advice_id"], corner_id),
            metric_rows=_metric_rows(result["metrics"]),
            brake_history=_brake_history(reference, customer, corner, result["metrics"]) if comparable else None,
        )
