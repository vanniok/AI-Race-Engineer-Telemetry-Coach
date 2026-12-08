"""Connect the host's live session and personal reference to the 3.0 beginner rules."""
from dataclasses import dataclass
import logging

from beginner_playback import BeginnerPlayback
from single_coach import Context, Frame, Point, Reference, SingleCoach
from single_coach.ac_car_gears import find_ac_cars, forward_gear_count
from single_coach.beginner_collisions import log_collision_voice
from beginner_phrases import load_phrases

logger = logging.getLogger(__name__)


@dataclass
class LapFeedbackWindow:
    time: float
    lap_number: int | None
    message: str | None = None


class BeginnerSession:
    def __init__(self, customer, subtitles=None, *, voice_enabled=True,
                 playback_factory=BeginnerPlayback, find_cars=find_ac_cars, count_gears=forward_gear_count,
                 phrases=None):
        self.coach = SingleCoach(phrases=load_phrases() if phrases is None else phrases)
        self.customer = customer
        self._playback = playback_factory(subtitles) if voice_enabled else None
        self._playback_factory = playback_factory
        self._subtitles = subtitles
        self._find_cars = find_cars
        self._count_gears = count_gears
        self._cars = None
        self._gears = {}
        self._reference_id = None
        self._reference = None
        self._previous_lap_number = None
        self._feedback = None

    def _maximum_gear(self, car):
        if car not in self._gears:
            if not self._gears:
                self._cars = self._find_cars()
            result = self._count_gears(self._cars, car) if self._cars is not None else None
            self._gears[car] = result if result is not None else {"ks_mazda_mx5_cup": 6}.get(car)
            if self._gears[car] is None:
                logger.info("初级教练：车型 %s 缺少最高挡数据，跳过升挡提醒。", car)
        return self._gears[car]

    def _load_reference(self, benchmark, context, live_length):
        if benchmark is None or context.surface not in ("dry", "wet") or live_length is None:
            self._reference_id = self._reference = None
            return None
        version = str(benchmark["id"])
        identity = (context.reference_key, version, live_length)
        if identity != self._reference_id:
            self._reference_id = identity
            self._reference = None
            try:
                stored_length = benchmark.get("track_length_m") or live_length
                # The host may save duplicate samples at its interpolated boundary.
                points = {}
                for point in benchmark["review_points"]:
                    progress = float(point["distance_pct"])
                    points[progress] = Point(progress, float(point["elapsed_time"]),
                                             float(point["speed"]), float(point["throttle"]),
                                             float(point["brake"]), float(point["steering"]))
                self._reference = Reference(context.reference_key, version, float(stored_length),
                                            tuple(points.values()))
            except (KeyError, TypeError, ValueError):
                logger.info("初级教练：历史参考圈 %s 缺少可用的逐点遥测。", version)
        return self._reference

    def update(self, now, sample, surface, benchmark, voice, completed_feedback=None):
        enabled = bool(voice.get("enabled", False))
        if sample is None:
            self.coach.expire(now)
        else:
            context = Context(self.customer, sample.session_id, sample.car_model, sample.track_name,
                              "beginner", surface)
            prior = self.coach.context
            if prior is not None and prior.session_key != context.session_key:
                self._feedback = self._previous_lap_number = None
                if self._playback is not None:
                    self._playback.cancel()
            raw_tick = sample.frame_tick
            tick = raw_tick if raw_tick is not None else int(sample.monotonic_time * 1e9)
            frame = Frame(sample.monotonic_time, tick, sample.lap_dist_pct, sample.speed_kmh,
                          sample.throttle, sample.brake, sample.steering, sample.gear,
                          sample.lap_completed, sample.track_length_m,
                          driving=sample.is_on_track and not sample.is_replay,
                          in_pit=sample.on_pit_road, tyres_out=sample.tyres_out,
                          auto_shift=sample.auto_shifter, lap_valid=sample.lap_valid, rpm=sample.rpm,
                          max_rpm=sample.max_rpm, max_gear=self._maximum_gear(sample.car_model),
                          collision_sequence=getattr(sample, "collision_sequence", None))
            reference = self._load_reference(benchmark, context, frame.track_length)
            self.coach.observe(frame, context, reference, muted=not enabled)
            if self.coach.completed is not None and self.coach.completed.valid:
                self._feedback = LapFeedbackWindow(frame.time, self._previous_lap_number)
            if (self._feedback is not None and completed_feedback is not None
                    and completed_feedback[0] == self._feedback.lap_number):
                self._feedback.message = completed_feedback[1]
            self._previous_lap_number = sample.lap

        if not enabled:
            if self._playback is not None:
                self._playback.cancel()
            return None
        if self._playback is None:
            self._playback = self._playback_factory(self._subtitles)
        prepare_downshift = getattr(self._playback, "prepare_downshift", None)
        if prepare_downshift is not None:
            prepare_downshift(self.coach.phrases["downshift"], voice)
        started = self._playback.update(now, self.coach)
        if started is not None and started[0].window.startswith("collision_"):
            event = started[0]
            log_collision_voice(event.collision_id, event.window, "已开播",
                                f"排队到开播 {(now - event.created) * 1000:.0f} ms")
            self.coach.beginner.collisions.started(started[0])
        if started is not None and started[0].window == "downshift":
            logger.info("初级降挡开播：触发时间 %.3f，触发到开播 %.0f ms。",
                        started[0].created, (now - started[0].created) * 1000)
        if self._playback.busy:
            return started
        event = self.coach.pop_ready(now)
        if event is not None:
            style = voice.get("style", "friendly")
            text = event.text(style)
            feedback = self._feedback
            if feedback is not None and event.created == feedback.time and event.rule in ("初8", "初9"):
                # The host can receive AC's official lap time one or more frames after the wrap.
                if feedback.message is None and now - feedback.time < 1.05:
                    self.coach.pending.append(event)
                    return started
                self._feedback = None
                if feedback.message:
                    template = "first_lap_finish" if event.rule == "初8" else "lap_finish"
                    text = self.coach.phrases[template].format(lap_feedback=feedback.message + " ")
            if event.window == "downshift":
                frame = self.coach.last
                logger.info("初级降挡提交：触发时间 %.3f，触发到提交 %.0f ms，"
                            "%d 挡，%.1f km/h，转速 %.0f/%.0f，刹车 %.0f%%，转向 %.3f rad。",
                            event.created, (now - event.created) * 1000, frame.gear, frame.speed,
                            frame.rpm, frame.max_rpm, frame.brake * 100, frame.steering)
            log_collision_voice(event.collision_id, event.window, "已提交语音合成")
            self._playback.submit(event, text, self.coach.generation, dict(voice))
        return started

    def close(self):
        self.coach.log_collision_end("关闭初级教练")
        if self._playback is not None:
            self._playback.close()
