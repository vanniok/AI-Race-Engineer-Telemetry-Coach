"""Offline AC rule evaluation. Inputs and outputs contain no audio dependencies."""
from collections import deque
from dataclasses import dataclass, field
from math import atan2, degrees, dist, hypot, isfinite
from pathlib import Path
from lupa import LuaRuntime

ROOT = Path(__file__).resolve().parent
LOW_FUEL_LITERS = 10.0
VEHICLE_CONTACT_MERGE_SECONDS = 1.0
THREE_WIDE_SETTINGS = {
    'minKmh': 15, 'laneMin': 1.0, 'laneMax': 6.5,
    'enter': 4.3, 'leave': 4.3, 'holdLaneMax': 8.0, 'holdLeave': 5.3,
    'confirm': 0.15, 'release': 0.3, 'stillEvery': 1.5, 'stillMax': 1,
}
SIDE_EVENTS = {
    'left': 'spotter.left', 'right': 'spotter.right', 'three': 'spotter.both',
    'clearLeft': 'spotter.clear_left', 'clearRight': 'spotter.clear_right',
    'clear': 'spotter.clear', 'stillLeft': 'spotter.hold_right',
    'stillRight': 'spotter.hold_left',
}


def number(value):
    return value if type(value) in (float, int) and isfinite(value) else None


def vector(car, key):
    xyz = car.get(key)
    if isinstance(xyz, list) and len(xyz) == 3 and all(number(x) is not None for x in xyz):
        return xyz
    return None


def running(car):
    return car.get('active') is True and car.get('connected') is True


def progress(car):
    lap, spline = number(car.get('lap_count')), number(car.get('spline'))
    return lap + spline if lap is not None and spline is not None and 0 <= spline < 1 else None


def time_at(history, position):
    for right, left in zip(reversed(history), reversed(list(history)[:-1])):
        a, t0 = left
        b, t1 = right
        if a <= position <= b and b > a:
            return t0 + (position - a) / (b - a) * (t1 - t0)
    return None


@dataclass(frozen=True)
class Call:
    event: str
    values: dict = field(default_factory=dict)


class Rules:
    def __init__(self):
        self.lua = LuaRuntime()
        self.module = self.lua.execute((ROOT / 'spotter_vendor/proximity.lua').read_text(encoding='utf-8'))
        self.three_wide_config = self.lua.table_from({
            **dict(self.module.defaults.items()), **THREE_WIDE_SETTINGS,
        })
        self.start_session()

    def start_session(self):
        self.once = set()
        self.race_live_at = None
        self.ahead_gap_reported = set()
        self.pit_welcomed = False
        self.pit_lobby_since = None
        self.cooldowns = {}
        self.rank = None
        self.fuel_samples = deque(maxlen=3)
        self.pit_exit = None
        self.finish_time = None
        self.restricted = False
        self.last_time = None
        self.last_sequence = None
        self.last_sim = None
        self.session_key = None
        self.invalidate()

    def reset_spotter(self):
        self.sides = self.module.new()
        self.three_wide_sides = self.module.new()
        self.three_wide_active = False
        self.deferred_clear = False

    def invalidate(self):
        self.reset_spotter()
        self.welcome_in_pit = False
        self.spin_reset()
        self.previous = {}
        self.previous_session = {}
        self.last_vehicle_contact = {}
        self.stable = {}
        self.histories = {}
        self.gap_marks = {}
        self.lap_pending = None
        self.lap_fuel = None
        
    def spin_reset(self):
        self.spin_previous_angle = None
        self.spin_previous_time = None
        self.spin_direction = 0
        self.spin_degrees = 0.0
        self.spin_confirmed = False
        self.spin_slow_since = None

    def spin_update(self, car, now, emit):
        look = vector(car, 'look_xyz')
        if look is None or hypot(look[0], look[2]) < 0.01:
            self.spin_reset()
            return

        angle = degrees(atan2(look[0], look[2]))
        previous_angle = self.spin_previous_angle
        previous_time = self.spin_previous_time
        self.spin_previous_angle = angle
        self.spin_previous_time = now

        if previous_angle is None or previous_time is None:
            return

        elapsed = now - previous_time
        if elapsed <= 0 or elapsed > 0.5:
            self.spin_reset()
            return

        # 将跨越 0°／360° 的变化还原为连续角度。
        change = (angle - previous_angle + 180) % 360 - 180
        angular_speed = abs(change) / elapsed
        direction = 1 if change > 0 else -1 if change < 0 else 0

        # 旋转达到每秒 45°后开始观察。
        if self.spin_direction == 0:
            if angular_speed <= 45 or direction == 0:
                return
            self.spin_direction = direction
            self.spin_degrees = abs(change)
            return

        # 反向旋转时，重新开始判断同向旋转。
        if direction and direction != self.spin_direction and angular_speed >= 15:
            self.spin_direction = 0
            self.spin_degrees = 0.0
            self.spin_confirmed = False
            self.spin_slow_since = None
            return

        if direction == self.spin_direction:
            self.spin_degrees += abs(change)

        if self.spin_degrees >= 360:
            self.spin_confirmed = True

        # 低于每秒 15°并持续 0.5 秒后结束本次观察。
        if angular_speed < 15:
            if self.spin_slow_since is None:
                self.spin_slow_since = now
            elif now - self.spin_slow_since >= 0.5:
                if self.spin_confirmed:
                    emit(
                        'hazard.spin',
                        turns=int(self.spin_degrees // 360),
                        degrees=round(self.spin_degrees, 1),
                    )
                self.spin_reset()
        else:
            self.spin_slow_since = None

    def side_valid(self, event):
        left, right = self.sides.left, self.sides.right
        candidate_l, candidate_r = self.sides.candL is not None, self.sides.candR is not None
        wide = self.three_wide_sides
        wide_left = self.three_wide_active and (wide.left or wide.candL is not None)
        wide_right = self.three_wide_active and (wide.right or wide.candR is not None)
        if event in ('spotter.left', 'spotter.hold_right'):
            return left and self.sides.freeL is None and not (right or candidate_r or wide_right)
        if event in ('spotter.right', 'spotter.hold_left'):
            return right and self.sides.freeR is None and not (left or candidate_l or wide_left)
        if event in ('spotter.both', 'spotter.hold'):
            return wide.left and wide.right and wide.freeL is None and wide.freeR is None
        if event == 'pit.welcome':
            return self.welcome_in_pit
        if event == 'spotter.clear':
            return not (left or right or candidate_l or candidate_r or wide_left or wide_right)
        if event == 'spotter.clear_left':
            return not (wide.left or wide.candL is not None) and wide.right and wide.freeR is None
        if event == 'spotter.clear_right':
            return not (wide.right or wide.candR is not None) and wide.left and wide.freeL is None
        return True

    def held(self, key, valid, now, duration):
        if not valid:
            self.stable.pop(key, None)
            return False
        return now - self.stable.setdefault(key, now) >= duration

    def update_three_wide(self, mapped, count, now, standard_reapproach):
        sides = self.three_wide_sides
        events = list(self.module.step(sides, mapped[0], mapped, count, 0, now, self.three_wide_config).values())
        calls = []
        if ('three' in events or standard_reapproach) and self.side_valid('spotter.both'):
            self.three_wide_active = True
            calls.append('spotter.both')
        elif self.three_wide_active:
            for event in ('clearLeft', 'clearRight'):
                output = SIDE_EVENTS[event]
                if event in events and self.side_valid(output):
                    calls.append(output)
            if ('stillLeft' in events or 'stillRight' in events) and self.side_valid('spotter.hold'):
                calls.append('spotter.hold')
        if self.three_wide_active and not (sides.left or sides.right or
                                          sides.candL is not None or sides.candR is not None):
            self.three_wide_active = False
            calls.append('spotter.clear')
        return calls

    def spotter(self, cars, now, emit):
        mapped = self.lua.table()
        for i, car in cars.items():
            xyz, look = vector(car, 'position_xyz'), vector(car, 'look_xyz')
            speed = number(car.get('speed_kmh'))
            if xyz is None or look is None or speed is None:
                continue
            mapped[i] = self.lua.table(x=xyz[0], z=xyz[2], lookX=look[0], lookZ=look[2],
                                       kmh=speed, valid=running(car),
                                       pit=car.get('in_pit'), pitlane=car.get('in_pit_lane'))
        if mapped[0] is None or not running(cars[0]) or cars[0].get('in_pit_lane'):
            self.reset_spotter()
            return
        count = max(cars) + 1
        both_already_confirmed = self.sides.left and self.sides.right
        events = list(self.module.step(self.sides, mapped[0], mapped, count,
                                       0, now, self.module.defaults).values())
        # Wider distances qualify three-wide episodes. Single-side calls keep their own geometry.
        standard_reapproach = both_already_confirmed and 'three' in events
        wide_calls = self.update_three_wide(mapped, count, now, standard_reapproach)
        for output in wide_calls:
            if output != 'spotter.clear':
                emit(output)
            elif not (self.sides.left or self.sides.right) and 'clear' not in events:
                events.append('clear')
        events = [event for event in events if event not in ('three', 'clearLeft', 'clearRight')]
        if wide_calls:
            events = [event for event in events if not event.startswith('still')]
        # A pending overlap on the other side suppresses full clearance until it resolves.
        if 'clear' in events and not self.side_valid('spotter.clear'):
            self.deferred_clear = True
            events.remove('clear')
        if self.sides.left or self.sides.right:
            self.deferred_clear = False
        if self.deferred_clear and self.side_valid('spotter.clear'):
            if 'clear' not in events:
                events.append('clear')
            self.deferred_clear = False
        if 'clear' in events:
            events = [event for event in events if not event.startswith('still')]
        hold = {'stillLeft', 'stillRight'}.intersection(events)
        if hold and self.sides.left and self.sides.right:
            events = [event for event in events if event not in hold]
        for event in events:
            output = SIDE_EVENTS[event]
            needs_valid_state = event.startswith('still') or (self.three_wide_active and event in ('left', 'right'))
            if needs_valid_state and not self.side_valid(output):
                continue
            emit(output)

    def update(self, frame, now):
        sequence, sim_time = number(frame.get('sequence')), number(frame.get('sim_ms'))
        session = frame.get('session') or {}
        key = (session.get('track_id'), session.get('index'), session.get('type'))
        if (self.session_key != key or
            (sequence is not None and self.last_sequence is not None and sequence <= self.last_sequence) or
            (sim_time is not None and self.last_sim is not None and sim_time < self.last_sim) or
            (self.previous_session.get('started') is True and session.get('started') is False
             and (number(session.get('to_start_ms')) or 0) > 0)):
            self.start_session()
        if self.last_time is not None and now - self.last_time > 1:
            self.invalidate()
            self.pit_lobby_since = None
        self.session_key, self.last_sequence, self.last_sim = key, sequence, sim_time
        self.last_time = now
        cars = {c['id']: c for c in frame['cars'] if type(c.get('id')) is int and 0 <= c['id'] < 256}
        me = cars.get(0)
        pit_lobby = (
            me is not None and running(me)
            and session.get('type') == 3
            and session.get('menu') is True
            and session.get('started') is False
            and not any(session.get(k) for k in ('paused', 'replay', 'online'))
            and number(me.get('speed_kmh')) is not None
            and 0 <= number(me.get('speed_kmh')) <= 1
            and number(me.get('throttle')) is not None
            and 0 <= number(me.get('throttle')) <= 0.05
        )

        if pit_lobby:
            self.invalidate()
            self.welcome_in_pit = True

            if self.pit_lobby_since is None:
                self.pit_lobby_since = now

            if not self.pit_welcomed and now - self.pit_lobby_since >= 0.5:
                self.pit_welcomed = True
                return [Call('pit.welcome')]

            return []

        self.pit_lobby_since = None

        if not me or not running(me) or any(
            session.get(k) for k in ('menu', 'paused', 'replay', 'online')
        ):
            self.invalidate()
            return []
        old = self.previous.get(0, {})
        # An AC penalty can land in the same frame as a jump back to the pits.
        old_penalty = number(old.get('penalty'))
        xyz, previous_xyz = vector(me, 'position_xyz'), vector(old, 'position_xyz')
        if xyz and previous_xyz and dist(xyz, previous_xyz) > 95:
            self.invalidate()
            old = {}
        results = []

        def emit(event, *, once=False, cooldown=0, **values):
            if once and event in self.once:
                return
            if now < self.cooldowns.get(event, -1):
                return
            if once:
                self.once.add(event)
            self.cooldowns[event] = now + cooldown
            results.append(Call(event, values))
        
        self.welcome_in_pit = (
            me.get('in_pit') is True or me.get('in_pit_lane') is True
        )
        exited_pit = (
            me.get('in_pit') is False and me.get('in_pit_lane') is False
        )

        if self.held('welcome_pit_exit', exited_pit, now, 2.0):
            self.pit_welcomed = False

        if self.held('welcome_pit_entry', self.welcome_in_pit, now, 0.5):
            speed = number(me.get('speed_kmh'))
            if not self.pit_welcomed and speed is not None and 0 <= speed < 20:
                self.pit_welcomed = True
                emit('pit.welcome')
        race = session.get('type') == 3
        started = session.get('started') is True
        live = race and started and me.get('race_finished') is not True
        if live and not me.get('in_pit') and not me.get('in_pit_lane'):
            self.spin_update(me, now, emit)
        else:
            self.spin_reset()
        if (not session or live) and not me.get('in_pit') and not me.get('in_pit_lane'):
            self.spotter(cars, now, emit)
        else:
            self.reset_spotter()

        lap, total = number(me.get('lap_count')), number(session.get('total_laps'))
        remaining = int(total - lap) if total and lap is not None and session.get('timed') is False else None
        rank = number(me.get('race_position'))
        flag, old_flag = session.get('flag'), self.previous_session.get('flag')
        if race:
            countdown = number(session.get('to_start_ms'))
            if not started and countdown is not None and 0 < countdown <= 10000:
                emit('race.ready', once=True)
            if flag == 2 and (live or 'race.start' in self.once):
                self.restricted = True
            if live and flag == 1 and old_flag != 1:
                if self.restricted and 'race.start' in self.once:
                    emit('race.resume', cooldown=12)
                else:
                    emit('race.start', once=True)
                self.restricted = False
            elif live and self.previous_session.get('started') is False and old_flag != 2 and flag != 2:
                emit('race.start', once=True)
            if me.get('race_finished') is True and (old.get('race_finished') is False or self.finish_time is not None):
                if self.finish_time is None:
                    self.finish_time = now
                rank_stable = self.held('finish_p1', rank == 1, now, 0.8)
                if 'race.finished' not in self.once and now - self.finish_time >= 1:
                    emit('race.win' if rank_stable else 'race.finish')
                    self.once.add('race.finished')
            if started:
                self.fastest_lap_updates(cars, emit)
            if live:
                self.race_updates(me, old, rank, flag, old_flag, remaining, now, emit)

        if started and me.get('race_finished') is not True:
            self.safety_updates(cars, me, old, session, now, emit, live, remaining, old_penalty=old_penalty)
            if live:
                self.pace_updates(cars, me, old, now, emit)
        self.previous, self.previous_session = cars, session
        return results

    def race_updates(self, me, old, rank, flag, old_flag, remaining, now, emit):
        old_rank = old.get('race_position')
        if rank and rank >= 1:
            if self.rank is None or old_rank is None:
                self.rank = rank
            if self.held(('rank', rank), rank == old_rank, now, 1) and rank != self.rank:
                self.rank = rank
                if rank == 1:
                    emit('race.lead', cooldown=8)
                else:
                    emit('race.position', cooldown=5, position=int(rank))
            for key in list(self.stable):
                if isinstance(key, tuple) and key[0] == 'rank' and key[1] != rank:
                    self.stable.pop(key)
        if remaining == 1 or flag == 14:
            emit('race.final_lap', once=True)
        old_lap, lap = old.get('lap_count'), me.get('lap_count')
        if remaining in (2, 3, 5) and number(old_lap) is not None and lap == old_lap + 1:
            emit('race.laps_remaining', laps=remaining)
        if flag != old_flag and not (me.get('in_pit') or me.get('in_pit_lane')):
            name = {2: 'flag.yellow', 12: 'flag.blue'}.get(flag)
            if name:
                emit(name, cooldown=6)

    def fastest_lap_updates(self, cars, emit):
        previous_cars = self.previous
        known = [c for c in previous_cars.values() if running(c)]
        known_bests = [number(c.get('best_lap_ms')) for c in known]
        complete = (bool(known) and set(previous_cars) == set(cars)
                    and all(value is not None and value >= 0 for value in known_bests))
        existing = [value for value in known_bests if value > 1000] if complete else []
        first_record_key = 'pace.first_overall_record'
        allow_first_record = complete and not existing and first_record_key not in self.once
        if existing:
            self.once.add(first_record_key)
        for car_id, current in cars.items():
            previous = previous_cars.get(car_id)
            if not previous or not running(previous) or not running(current):
                continue
            best = number(current.get('best_lap_ms'))
            old_best = number(previous.get('best_lap_ms'))
            if best is None or best <= 1000 or old_best is None or old_best < 0:
                continue
            if old_best > 1000 and best >= old_best:
                continue
            if old_best == best:
                continue
            lap_time = f'{int(best) // 60000}分{(int(best) % 60000) / 1000:.3f}秒'
            other_bests = [number(c.get('best_lap_ms')) for i, c in cars.items()
                           if i != car_id and running(c)]
            other_bests = [value for value in other_bests if value is not None and value > 1000]
            overall = (bool(existing) or allow_first_record) and all(
                best < record for record in existing + other_bests
            )
            if overall and not existing:
                self.once.add(first_record_key)
            if car_id == 0:
                if overall:
                    emit('pace.overall_best')
                elif old_best > 1000:
                    emit('pace.personal_best')
            elif overall:
                rank = number(current.get('race_position'))
                if rank is not None and rank >= 1:
                    emit('pace.opponent_overall_best', position=int(rank), lap_time=lap_time)
    def pace_updates(self, cars, me, old, now, emit):
        if self.race_live_at is None:
            self.race_live_at = now
        lap, old_lap = number(me.get('lap_count')), number(old.get('lap_count'))
        last_ms = number(me.get('last_lap_ms'))
        if lap is not None and old_lap is not None and lap == old_lap + 1:
            self.lap_pending = (lap, now, old.get('last_lap_ms'))
        if self.lap_pending:
            target_lap, at, previous = self.lap_pending
            if lap != target_lap or now - at > 2:
                self.lap_pending = None
            elif last_ms and last_ms > 1000 and (last_ms != previous or now - at >= 0.5):
                minutes, ms = divmod(int(last_ms), 60000)
                emit('pace.lap_time', lap_time=f'{minutes}分{ms / 1000:.3f}秒')
                self.lap_pending = None
        for i, car in cars.items():
            value = progress(car)
            history = self.histories.setdefault(i, deque(maxlen=160))
            if value is None or car.get('in_pit_lane') or not running(car) or (history and value < history[-1][0]):
                history.clear()
            if value is not None and running(car) and not car.get('in_pit_lane'):
                history.append((value, now))
        rank = number(me.get('race_position'))
        own = progress(me)
        if rank is None or own is None or me.get('in_pit_lane'):
            self.gap_marks.clear()
            return
        for offset, label in ((-1, 'ahead'), (1, 'behind')):
            target = next((c for i, c in cars.items() if i and c.get('race_position') == rank + offset and running(c)), None)
            if target is None or progress(target) is None or target.get('in_pit_lane'):
                self.gap_marks.pop(label, None)
                continue
            position = min(own, progress(target))
            their_time = time_at(self.histories[target['id']], position)
            my_time = time_at(self.histories[0], position)
            if their_time is None or my_time is None:
                self.gap_marks.pop(label, None)
                continue
            gap = (my_time - their_time) * -offset
            if not 0.25 <= gap <= 12:
                self.gap_marks.pop(label, None)
                continue
            if label == 'ahead':
                target_id = target['id']
                if now - self.race_live_at >= 15 and target_id not in self.ahead_gap_reported:
                    self.ahead_gap_reported.add(target_id)
                    emit('pace.gap_ahead_closing', gap_seconds=f'{gap:.1f}')
                continue
            saved = self.gap_marks.get(label)
            if saved and saved[0] == target['id'] and now - saved[1] < 3:
                continue
            self.gap_marks[label] = (target['id'], now, gap)
            if saved and saved[0] == target['id'] and saved[2] - gap >= 0.45:
                emit('pace.gap_' + label + '_closing', cooldown=20, gap_seconds=f'{gap:.1f}')

    def safety_updates(self, cars, me, old, session, now, emit, live, remaining, *, old_penalty):
        speed = number(me.get('speed_kmh'))
        if speed is None:
            return
        pitlane = me.get('in_pit_lane')
        track = number(session.get('track_m'))
        spline = number(me.get('spline'))
        if track and track > 0 and spline is not None:
            self.traffic(cars, me, old, now, emit, live, speed, track, spline)
        if me.get('physics') is True:
            limit = number(session.get('pit_limit_kmh'))
            speeding = pitlane is True and limit is not None and limit > 0 and speed > limit + 2
            if self.held('speeding', speeding, now, 0.35):
                emit('rules.pit_speeding', once=True)
            elif not speeding:
                self.once.discard('rules.pit_speeding')
            cuts, old_cuts = number(me.get('cuts')), number(old.get('cuts'))
            wheels = number(me.get('wheels_out'))
            old_wheels = number(old.get('wheels_out'))

            cut_detected = (
                cuts is not None and old_cuts is not None and cuts > old_cuts
            )
            four_wheels_out = (
                wheels == 4 and old_wheels is not None and old_wheels < 4
            )

            if not pitlane and (cut_detected or four_wheels_out):
                emit('rules.track_limits', cooldown=3)
            depth = number(me.get('collision_depth'))
            other = number(me.get('collided_with'))
            vehicle_collision = other is not None and other > 0
            contacts = number(me.get('vehicle_contact_count'))
            old_contacts = number(old.get('vehicle_contact_count'))
            if contacts is not None:
                contact_started = old_contacts is not None and contacts > old_contacts
            else:
                contact_started = bool(
                    old and vehicle_collision and depth and depth > 0
                    and (other != number(old.get('collided_with'))
                         or (number(old.get('collision_depth')) or 0) <= 0)
                )

            damage, previous_damage = me.get('damage'), old.get('damage')
            if live and not pitlane and me.get('in_pit') is not True and contact_started:
                contact_other = number(me.get('vehicle_contact_other'))
                if contact_other is None or contact_other <= 0:
                    contact_other = other if vehicle_collision else None
                last_contact = self.last_vehicle_contact.get(contact_other)
                self.last_vehicle_contact[contact_other] = now
                if last_contact is None or now - last_contact >= VEHICLE_CONTACT_MERGE_SECONDS:
                    emit('car.contact')
            elif (not pitlane and not vehicle_collision and depth and depth > 0
                  and isinstance(damage, list) and isinstance(previous_damage, list)):
                if any(number(a) is not None and number(b) is not None and a > b + 0.2 for a, b in zip(damage, previous_damage)):
                    emit('car.possible_damage', cooldown=8)
        penalty = number(me.get('penalty'))
        if penalty in (2, 3, 4) and old_penalty is not None and penalty != old_penalty:
            emit('rules.penalty', cooldown=3)
        if live and me.get('physics') is True:
            self.fuel(me, old, now, emit, remaining)

    def traffic(self, cars, me, old, now, emit, live, speed, track, spline):
        xyz = vector(me, 'position_xyz')
        if xyz is None:
            return
        if old.get('in_pit_lane') is True and me.get('in_pit_lane') is False and 15 < speed < 155:
            self.pit_exit = spline
        slow, rejoin, exit_traffic = False, False, False
        wheels, old_wheels = number(me.get('wheels_out')), number(old.get('wheels_out'))
        for i, c in cars.items():
            if i == 0 or not running(c):
                continue
            other_xyz, other_spline, other_speed = vector(c, 'position_xyz'), number(c.get('spline')), number(c.get('speed_kmh'))
            if other_xyz is None or other_spline is None or other_speed is None or abs(other_xyz[1] - xyz[1]) > 4:
                continue
            along = ((other_spline - spline + 0.5) % 1 - 0.5) * track
            distance = dist(xyz, other_xyz)
            if live and c.get('in_pit_lane') is True and self.previous.get(i, {}).get('in_pit_lane') is False:
                role = ('领跑车' if c.get('race_position') == 1 else
                        '前车' if 0 < along < 250 else '后车' if -250 < along < 0 else None)
                if role:
                    emit('pit.opponent_entered', cooldown=2, opponent_role=role)
            if c.get('in_pit_lane') or c.get('in_pit'):
                continue
            if (not me.get('in_pit_lane') and speed > 40 and 8 < along < 100 and distance < 100
                and other_speed < 25 and speed - other_speed > 40):
                slow = True
            if (me.get('physics') is True and not me.get('in_pit_lane') and wheels is not None and old_wheels is not None
                and wheels >= 2 and wheels < old_wheels and speed > 8 and -80 < along < 8
                and distance < 80 and other_speed > speed + 15):
                rejoin = True
            if self.pit_exit is not None and me.get('in_pit_lane') and not me.get('in_pit') and speed > 10:
                to_exit = (self.pit_exit - spline) % 1 * track
                to_other = ((other_spline - self.pit_exit + 0.5) % 1 - 0.5) * track
                exit_traffic |= to_exit < 55 and -70 < to_other < 20 and distance < 100
        if self.held('slow_ahead', slow, now, 0.45):
            emit('hazard.ahead', cooldown=10)
        if rejoin:
            emit('hazard.rejoin', cooldown=8)
        if self.held('pit_exit', exit_traffic, now, 0.25):
            emit('pit.exit_traffic', cooldown=10)

    def fuel(self, me, old, now, emit, remaining):
        fuel, previous = number(me.get('fuel_l')), number(old.get('fuel_l'))
        lap, old_lap = number(me.get('lap_count')), number(old.get('lap_count'))
        if fuel is None or fuel < 0:
            return
        if previous is not None and fuel > previous + 0.3:
            self.fuel_samples.clear()
            self.lap_fuel = None
            self.once.difference_update({'fuel.5', 'fuel.2', 'fuel.1', 'fuel.box_this_lap', 'fuel.low'})
        if me.get('in_pit_lane'):
            self.lap_fuel = None
            return
        low_fuel = fuel <= LOW_FUEL_LITERS and not me.get('in_pit')
        if lap is not None and old_lap is not None and lap == old_lap + 1:
            if self.lap_fuel and self.lap_fuel[0] == old_lap:
                used = self.lap_fuel[1] - fuel
                if used > 0.12:
                    self.fuel_samples.append(used)
            self.lap_fuel = (lap, fuel)
        estimate = number(me.get('fuel_per_lap_l'))
        if lap is None:
            estimate = None
        elif len(self.fuel_samples) >= 2:
            estimate = sum(self.fuel_samples) / len(self.fuel_samples)
        elif lap < 2:
            estimate = None
        if estimate is None or estimate <= 0.12:
            if low_fuel:
                emit('fuel.low', once=True)
            return
        range_laps = fuel / estimate
        spline = number(me.get('spline'))
        if remaining and spline is not None and 0 <= spline <= 1 and 0.15 < range_laps <= 1.15 and remaining - spline > range_laps + 0.15:
            if 'fuel.box_this_lap' not in self.once:
                self.once.update({'fuel.5', 'fuel.2', 'fuel.1'})
                if low_fuel:
                    self.once.add('fuel.low')
                emit('fuel.box_this_lap', once=True)
                return
        threshold = next((n for n in (1, 2, 5) if range_laps <= n + 0.15), None)
        if threshold is not None and f'fuel.{threshold}' not in self.once:
            self.once.update(f'fuel.{n}' for n in (1, 2, 5) if n >= threshold)
            if low_fuel:
                self.once.add('fuel.low')
            emit('fuel.range', laps=int(range_laps))
        elif low_fuel:
            emit('fuel.low', once=True)
