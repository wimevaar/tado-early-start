"""Deterministic cycle and sample processing for measured heating evidence."""

from datetime import timedelta
from .training_data import valid


def demand_state(percent, climate_mode, action):
    """Return true, false or unknown; an explicit off conflict is unknown."""
    if valid(percent, 0, 100):
        if percent > 0 and climate_mode == 'off':
            return None
        return percent > 0
    if climate_mode == 'off':
        return False
    if climate_mode in ('heat', 'auto'):
        if action == 'heating':
            return True
        if action in ('idle', 'off'):
            return False
    return None


def auxiliary_state(entity_id, state, action=None):
    """Return False only when a configured supported auxiliary is known off."""
    if not entity_id or state in (None, 'unknown', 'unavailable'):
        return None
    if entity_id.startswith('switch.'):
        return False if state == 'off' else True if state == 'on' else None
    if entity_id.startswith('climate.'):
        if state == 'off' or (state in ('heat', 'auto') and action in ('idle', 'off')):
            return False
        if state in ('heat', 'auto') and action == 'heating':
            return True
    return None


class CycleCollector:
    """Consume time-ordered states; observations are only explicit measurements."""

    def __init__(self, source, fingerprint, has_auxiliary=False):
        self.source = source
        self.fingerprint = fingerprint
        self.has_auxiliary = has_auxiliary
        self.aux_off_since = None
        self.current = None
        self.pending_zero = None
        self.observations = []
        self.cycles = []
        self.rates = []
        self.durations = []
        self.last_observation = None
        self.last_at = None
        self.target = None
        self.target_epoch = 0

    def _record(self, kind, start, end, **kwargs):
        return {'id': f'{kind}:{self.fingerprint}:{start.isoformat()}:{end.isoformat()}',
                'source': self.source, 'fingerprint': self.fingerprint, 'dataset_version': 3,
                'started_at': start.isoformat(), 'ended_at': end.isoformat(), **kwargs}

    def advance(self, at):
        if self.pending_zero is not None and at >= self.pending_zero + timedelta(minutes=15):
            self._close(self.pending_zero, 'demand_ended')

    def update(self, at, indoor, target, outdoor, demand, auxiliary=None, *, measured=False,
               demand_percent=None, hvac_action=None):
        if self.last_at is not None and at < self.last_at:
            raise ValueError('events must be ordered')
        self.advance(at)
        self.last_at = at
        target = target if valid(target, 0, 40) else None
        if target != self.target:
            self.target = target
            self.target_epoch += 1
        if self.has_auxiliary:
            if auxiliary is not False:
                self.aux_off_since = None
            elif self.aux_off_since is None:
                self.aux_off_since = at
            clean = auxiliary is False and at - self.aux_off_since >= timedelta(minutes=10)
        else:
            clean = True
        indoor_valid = valid(indoor, -10, 50)
        eligible = clean and indoor_valid and demand is not None
        if self.current and not eligible:
            end = min(at, self.pending_zero) if self.pending_zero else at
            self._close(end, 'interrupted')
        if self.current and demand is False:
            if self.pending_zero is None:
                self.pending_zero = at
        elif self.current and demand is True:
            self.pending_zero = None
        if self.current is None and eligible and demand is True:
            self.current = {'start': at, 'observations': [], 'flags': set()}
            self.last_observation = None
        if not measured or not indoor_valid:
            return
        outdoor = outdoor if valid(outdoor, -60, 65) else None
        flags = []
        if not clean:
            flags.append('auxiliary')
        if demand is None:
            flags.append('unknown_demand')
        if self.current is None:
            flags.append('outside_cycle')
        if self.last_observation:
            previous = self.last_observation
            if at - previous['at'] <= timedelta(minutes=5) and abs(indoor - previous['indoor']) > 2:
                flags.append('sensor_jump')
        row = self._record('observation', at, at, indoor_c=indoor, target_temperature_c=target,
                           outdoor_c=outdoor, demand_percent=demand_percent, hvac_action=hvac_action,
                           auxiliary_status=auxiliary, quality_flags=flags,
                           cycle_id=(self.current['start'].isoformat() if self.current else None))
        self.observations.append(row)
        if self.current is not None:
            point = {'at': at, 'indoor': indoor, 'target': target, 'target_epoch': self.target_epoch,
                     'outdoor': outdoor, 'flags': flags}
            self.current['observations'].append(point)
            self.last_observation = point

    def _close(self, end, reason):
        cycle = self.current
        if cycle is None:
            return
        points = [p for p in cycle['observations'] if p['at'] <= end]
        self._derive(points)
        self.cycles.append(self._record('cycle', cycle['start'], end, reason=reason,
            duration_minutes=(end-cycle['start']).total_seconds()/60,
            observation_count=len(points), delta_c=(points[-1]['indoor']-points[0]['indoor']) if len(points)>1 else None))
        self.current = None
        self.pending_zero = None
        self.last_observation = None

    def _derive(self, points):
        segment = []
        for p in points:
            if p['flags']:
                self._derive_segment(segment)
                segment = []
            else:
                segment.append(p)
        self._derive_segment(segment)

    def _derive_segment(self, points):
        start = 0
        end = 1
        while end < len(points):
            a, b = points[start], points[end]
            minutes = (b['at']-a['at']).total_seconds()/60
            if minutes > 360:
                start += 1
                end = max(end, start+1)
                continue
            rise = b['indoor']-a['indoor']
            if 15 <= minutes <= 360 and rise >= 0.1-1e-9 and 0.02/60-1e-12 <= rise/minutes <= 0.3+1e-12:
                self.rates.append(self._record('rate', a['at'], b['at'], rate_c_per_minute=rise/minutes,
                                  outdoor_c=a['outdoor'], start_temperature_c=a['indoor'], target_temperature_c=a['target']))
                start = end
            end += 1
        baseline = None
        target = None
        target_epoch = None
        completed = False
        baseline_seen = False
        for p in points:
            if p['target_epoch'] != target_epoch:
                target_epoch = p['target_epoch']
                target = p['target']
                baseline = None
                completed = False
                baseline_seen = False
            if target is None:
                continue
            if not baseline_seen:
                baseline_seen = True
                gap = target-p['indoor']
                if gap > 0.1+1e-9 and gap <= 20:
                    baseline = p
                continue
            if baseline is None:
                continue
            minutes = (p['at']-baseline['at']).total_seconds()/60
            if not completed and 1 <= minutes <= 720 and p['indoor'] >= target-0.1-1e-9 and p['indoor'] > baseline['indoor']:
                self.durations.append(self._record('duration', baseline['at'], p['at'], gap_c=target-baseline['indoor'],
                    start_temperature_c=baseline['indoor'], target_temperature_c=target,
                    outstanding_gap_c=target-p['indoor'], outdoor_c=baseline['outdoor'], minutes=minutes))
                completed = True
