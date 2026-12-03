"""Выбор порядка поиска по измерениям, без изменения обязательных условий.

Границы — стартовые эксплуатационные гипотезы, не обещание пользователю.
Q оценивается только по полностью оценённым первым порциям, не по баллам LLM.
Даже такой сигнал смещён добровольной обратной связью; нужны контрольные прогоны.
"""
from dataclasses import asdict, dataclass
import hashlib
import json
import math

VERSION = 'ordering-v1'
NAMES = ('focused', 'expanded')


@dataclass(frozen=True)
class Bounds:
    batch: int = 3
    seconds: float = 180
    quality_target: float = .8
    quality_floor: float = .7
    min_runs: int = 5
    min_votes: int = 20
    completion_floor: float = .8


def cohort(search):
    # Служебные поля запуска не должны разрушать сравнимость одинаковых условий.
    filters = {k: v for k, v in search['filters'].items()
               if not k.startswith('_') and k not in ('budget_parts',)}
    identity = [VERSION, search['tg_id'], search['project'], search['project_kind'], search['kind'], filters,
                (search['filters'].get('_window_seconds') or search['filters'].get('budget_parts', 1))]
    return hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def wilson(successes, count):
    if not count:
        return None
    p, z = successes / count, 1.96
    return max(0., (p + z*z/(2*count) - z*math.sqrt(p*(1-p)/count + z*z/(4*count*count))) / (1+z*z/count))


def summarize(history, bounds):
    out = []
    for name in NAMES:
        runs = [r for r in history if r['strategy'] == name]
        # Один и тот же человек в повторных прогонах не создаёт новые независимые оценки.
        ratings = {}
        for run in runs:
            if len(run.get('ratings', [])) == bounds.batch:
                for key, suitable in run['ratings']:
                    ratings.setdefault(key, bool(suitable))
        lower = wilson(sum(ratings.values()), len(ratings))
        times = sorted(float(r['batch_seconds']) for r in runs if r.get('batch_seconds') is not None)
        # Незавершённая порция занимает хвост, а не исчезает из статистики времени.
        rank = max(0, math.ceil(.8 * len(runs)) - 1)
        p80 = times[rank] if times and rank < len(times) else None
        # Консервативная наблюдаемая доля: отмена до порции — цензурирование, не доказанный провал.
        completion = len(times) / len(runs) if runs else 0
        known = len(runs) >= bounds.min_runs and len(ratings) >= bounds.min_votes
        out.append({'name': name, 'runs': len(runs), 'votes': len(ratings), 'quality_lower': lower,
                    'batch_p80_seconds': p80, 'completion': completion, 'known': known,
                    'censored_runs': sum(bool(r.get('censored')) for r in runs)})
    return out


def choose(history, bounds=None):
    bounds = bounds or Bounds()
    stats = summarize(history, bounds)
    attempt = 1 + max(len(history), max((r.get("attempt", 0) for r in history), default=0))
    safe = [s for s in stats if s['known'] and s['quality_lower'] >= bounds.quality_floor]
    def speed(s):
        return s['batch_p80_seconds'] if s['batch_p80_seconds'] is not None else math.inf
    frontier = [s for s in safe if not any(
        other['quality_lower'] >= s['quality_lower'] and speed(other) <= speed(s)
        and (other['quality_lower'] > s['quality_lower'] or speed(other) < speed(s)) for other in safe)]
    feasible = [s for s in frontier if s['quality_lower'] >= bounds.quality_target
                and speed(s) <= bounds.seconds and s['completion'] >= bounds.completion_floor]
    blocked = False
    unknown = [s for s in stats if not s['known']]
    # Редкая смена порядка даёт данные альтернативе; проверки допуска не меняются.
    explore = unknown and attempt % 5 == 0
    if explore:
        chosen, reason = min(unknown, key=lambda s: s['runs']), 'collecting_evidence'
    elif feasible:
        chosen, reason = min(feasible, key=speed), 'within_bounds'
    elif safe:
        # Сначала сохраняем целевое качество; ожидание предпочтительнее нерелевантной выдачи.
        quality = [s for s in safe if s['quality_lower'] >= bounds.quality_target]
        chosen = min(quality, key=speed) if quality else max(safe, key=lambda s: (s['quality_lower'], -speed(s)))
        reason = 'quality_before_speed' if quality else 'above_quality_floor'
    else:
        unknown = [s for s in stats if not s['known']]
        if unknown:
            name = 'expanded' if attempt % 5 == 0 else 'focused'
            chosen = next((s for s in unknown if s['name'] == name), unknown[0])
            reason = 'collecting_evidence'
        else:
            chosen, reason, blocked = stats[0], 'review_goal', True
    return {**chosen, 'reason': reason, 'blocked': blocked, 'version': VERSION,
            'attempt': attempt, 'bounds': asdict(bounds), 'frontier': [s['name'] for s in frontier], 'cohort_runs': len(history)}
