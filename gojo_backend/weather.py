"""Process-local weather forecasts. Not a schedule, memory, or fact authority.

Open-Meteo is fetched only by refresh(). Chat and schedule revision read the
cache and do not open a network connection. A failed refresh keeps the previous
entry. Nothing here is written to the database.
"""
from __future__ import annotations

import copy
import threading
from datetime import date, datetime, timedelta, timezone

import requests

from config import CN_TZ
from places_engine import CITIES


_CACHE: dict[str, tuple[datetime, dict]] = {}
_LOCK = threading.Lock()
_MAX_AGE = timedelta(hours=6)
_FORECAST_URL = 'https://api.open-meteo.com/v1/forecast'

_PERIODS = (
    ('morning', '上午', 6, 12),
    ('afternoon', '下午', 12, 18),
    ('evening', '晚上', 18, 24),
)


def _normalize_city(city) -> str:
    return str(city or '').strip().lower()


def _aware(now):
    if now is None:
        return datetime.now(CN_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=CN_TZ)
    return now


def weather_label(code):
    """Map a WMO code to Chinese. Unknown codes return None."""
    if code is None or isinstance(code, bool):
        return None
    try:
        code = int(code)
    except (TypeError, ValueError):
        return None
    if code == 0:
        return '晴'
    if code == 1:
        return '大致晴'
    if code == 2:
        return '多云'
    if code == 3:
        return '阴'
    if code in (45, 48):
        return '雾'
    if 51 <= code <= 57:
        return '毛毛雨'
    if code == 61:
        return '小雨'
    if code == 63:
        return '中雨'
    if code == 65:
        return '大雨'
    if code in (66, 67):
        return '冻雨'
    if 71 <= code <= 77:
        return '雪'
    if 80 <= code <= 82:
        return '阵雨'
    if code in (85, 86):
        return '阵雪'
    if 95 <= code <= 99:
        return '雷雨'
    return None


def _temp_text(value):
    number = round(float(value), 1)
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return f'{number:.1f}'


def _optional_number(value, kind):
    if value is None:
        return None
    try:
        return kind(value)
    except (TypeError, ValueError):
        return None


def _local_time(text, offset):
    parsed = datetime.fromisoformat(str(text))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=offset)
    return parsed


def _parse_forecast(payload):
    if not isinstance(payload, dict):
        return None
    offset_seconds = payload.get('utc_offset_seconds')
    if not isinstance(offset_seconds, int) or isinstance(offset_seconds, bool):
        return None
    offset = timezone(timedelta(seconds=offset_seconds))
    hourly = payload.get('hourly') or {}
    times = hourly.get('time') or []
    temperatures = hourly.get('temperature_2m') or []
    probabilities = hourly.get('precipitation_probability') or []
    codes = hourly.get('weather_code') or []
    if not times or not (len(times) == len(temperatures) == len(probabilities) == len(codes)):
        return None
    hours = []
    for index, text in enumerate(times):
        try:
            moment = _local_time(text, offset)
        except (TypeError, ValueError):
            return None
        hours.append({
            'time': moment,
            'temperature_2m': _optional_number(temperatures[index], float),
            'precipitation_probability': _optional_number(probabilities[index], int),
            'weather_code': _optional_number(codes[index], int),
        })
    current_raw = payload.get('current') if isinstance(payload.get('current'), dict) else {}
    current = None
    if current_raw.get('time'):
        try:
            current = {
                'time': _local_time(current_raw.get('time'), offset),
                'temperature_2m': _optional_number(current_raw.get('temperature_2m'), float),
                'weather_code': _optional_number(current_raw.get('weather_code'), int),
            }
        except (TypeError, ValueError):
            return None
    daily_raw = payload.get('daily') if isinstance(payload.get('daily'), dict) else {}
    daily_times = daily_raw.get('time') or []
    daily_codes = daily_raw.get('weather_code') or []
    daily_max = daily_raw.get('temperature_2m_max') or []
    daily_min = daily_raw.get('temperature_2m_min') or []
    daily = []
    width = min(len(daily_times), len(daily_codes), len(daily_max), len(daily_min))
    for index in range(width):
        try:
            daily_date = date.fromisoformat(str(daily_times[index])[:10])
        except (TypeError, ValueError):
            continue
        daily.append({
            'date': daily_date,
            'weather_code': _optional_number(daily_codes[index], int),
            'temperature_2m_max': _optional_number(daily_max[index], float),
            'temperature_2m_min': _optional_number(daily_min[index], float),
        })
    return {
        'utc_offset_seconds': offset_seconds,
        'current': current,
        'hourly': hours,
        'daily': daily,
    }


def refresh(city) -> bool:
    """Fetch one forecast and store it. Any failure keeps the previous cache."""
    key = _normalize_city(city)
    info = CITIES.get(key)
    if not info:
        print(f'[weather] {key} refresh failed: unknown city')
        return False
    try:
        response = requests.get(
            _FORECAST_URL,
            params={
                'latitude': info['lat'],
                'longitude': info['lng'],
                'current': 'temperature_2m,weather_code',
                'hourly': 'temperature_2m,precipitation_probability,weather_code',
                'daily': 'weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max',
                'timezone': 'Asia/Tokyo',
                'forecast_days': 3,
            },
            timeout=5,
        )
        response.raise_for_status()
        parsed = _parse_forecast(response.json())
        if not parsed:
            print(f'[weather] {key} refresh failed: invalid forecast')
            return False
        with _LOCK:
            _CACHE[key] = (datetime.now(CN_TZ), parsed)
        print(f'[weather] {key} ok')
        return True
    except Exception as exc:
        print(f'[weather] {key} refresh failed: {exc}')
        return False


def get_cached(city, now=None):
    """Return a cached forecast, or None. This function never uses the network."""
    key = _normalize_city(city)
    moment = _aware(now)
    with _LOCK:
        entry = _CACHE.get(key)
        if not entry:
            return None
        fetched_at, payload = entry
        if moment - fetched_at > _MAX_AGE:
            return None
        return copy.deepcopy(payload)


def get_forecast(city, now=None, allow_fetch=False):
    """Use the cache. Fetch only when allowed and nothing usable is cached."""
    cached = get_cached(city, now)
    if cached is not None:
        return cached
    if not allow_fetch:
        return None
    try:
        fetched = refresh(city)
    except Exception as exc:
        print(f'[weather] {_normalize_city(city)} refresh failed: {exc}')
        return None
    if not fetched:
        return None
    return get_cached(city, now)


def precipitation_probability_at(forecast, when):
    """Rain probability for the clock hour that contains ``when``."""
    if not isinstance(forecast, dict) or when is None or when.tzinfo is None:
        return None
    for slot in forecast.get('hourly') or []:
        start = slot.get('time')
        if start is None or getattr(start, 'tzinfo', None) is None:
            continue
        if start <= when < start + timedelta(hours=1):
            probability = slot.get('precipitation_probability')
            if probability is None:
                return None
            return int(probability)
    return None


def _calendar_day(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.date()
        return value.astimezone(CN_TZ).date()
    return value


def day_summary(forecast, day):
    """Weather and CN_TZ period rain probabilities for one China calendar day."""
    if not isinstance(forecast, dict) or day is None:
        return None
    target = _calendar_day(day)
    daily = None
    for row in forecast.get('daily') or []:
        if row.get('date') == target:
            daily = row
            break
    if not daily:
        return None
    label = weather_label(daily.get('weather_code'))
    high = daily.get('temperature_2m_max')
    low = daily.get('temperature_2m_min')
    if label is None or high is None or low is None:
        return None
    collected = {name: [] for name, _title, _begin, _end in _PERIODS}
    for slot in forecast.get('hourly') or []:
        start = slot.get('time')
        if start is None or getattr(start, 'tzinfo', None) is None:
            continue
        local = start.astimezone(CN_TZ)
        if local.date() != target:
            continue
        for name, _title, begin, end in _PERIODS:
            if begin <= local.hour < end:
                if slot.get('precipitation_probability') is not None:
                    collected[name].append(int(slot['precipitation_probability']))
                break
    if any(not collected[name] for name, _title, _begin, _end in _PERIODS):
        return None
    return {
        'weather': label,
        'max': _temp_text(high),
        'min': _temp_text(low),
        'morning': max(collected['morning']),
        'afternoon': max(collected['afternoon']),
        'evening': max(collected['evening']),
    }


def _conditions(code, temperature):
    """Usable weather label and temperature, or None when either is missing."""
    label = weather_label(code)
    if label is None or temperature is None:
        return None
    return label, temperature


def _hour_containing(forecast, moment):
    for slot in forecast.get('hourly') or []:
        start = slot.get('time')
        if start is None or getattr(start, 'tzinfo', None) is None:
            continue
        if start <= moment < start + timedelta(hours=1):
            return slot
    return None


def format_now_text(forecast, city, now) -> str:
    """One short block for chat. Empty when the cache cannot support it.

    "Now" is the hourly slot that contains ``now``. A current observation is
    only a fallback, and only when it is at most an hour old. The rain phrase
    uses hours from that slot through the end of the China calendar day.
    """
    if not isinstance(forecast, dict) or now is None:
        return ''
    info = CITIES.get(_normalize_city(city))
    if not info:
        return ''
    moment = _aware(now)
    observed = None
    slot = _hour_containing(forecast, moment)
    if slot is not None:
        observed = _conditions(slot.get('weather_code'), slot.get('temperature_2m'))
    if observed is None:
        current = forecast.get('current') or {}
        current_time = current.get('time')
        if (current_time is not None
                and getattr(current_time, 'tzinfo', None) is not None
                and abs(moment - current_time) <= timedelta(hours=1)):
            observed = _conditions(
                current.get('weather_code'), current.get('temperature_2m'))
    if observed is None:
        return ''
    label, temperature = observed
    local = moment.astimezone(CN_TZ)
    day_end = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    hour_start = moment.replace(minute=0, second=0, microsecond=0)
    remaining = {name: [] for name, _title, _begin, _end in _PERIODS}
    for item in forecast.get('hourly') or []:
        start = item.get('time')
        if start is None or getattr(start, 'tzinfo', None) is None:
            continue
        if start < hour_start or start >= day_end:
            continue
        probability = item.get('precipitation_probability')
        if probability is None:
            continue
        clock = start.astimezone(CN_TZ)
        if clock.date() != local.date():
            continue
        for name, _title, begin, end in _PERIODS:
            if begin <= clock.hour < end:
                remaining[name].append(int(probability))
                break
    upcoming = '不太会下雨'
    for name, title, _begin, _end in _PERIODS:
        if remaining[name] and max(remaining[name]) >= 50:
            upcoming = f'{title}降雨概率{max(remaining[name])}%'
            break
    return (
        f"【你所在城市此刻的天气（{info['name_cn']}，真实）】\n"
        f"现在{label}，{_temp_text(temperature)}°C。今天接下来：{upcoming}。\n"
        '聊到天气、出门、穿衣时照实说；不要主动播报天气。'
    )


def current_city(character_id, user_id, day) -> str:
    """Read today's schedule city. Missing or unreadable rows use tokyo."""
    try:
        from db import get_conn
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                '''SELECT provenance->>'city'
                   FROM char_schedule
                   WHERE character_id=%s AND user_id=%s AND sched_date=%s
                     AND COALESCE(provenance->>'city', '') <> ''
                   LIMIT 1''',
                (character_id, user_id, day))
            row = cur.fetchone()
        finally:
            cur.close()
            conn.close()
        if row and row[0]:
            return str(row[0]).strip().lower()
    except Exception as exc:
        print(f'[weather] current_city failed: {exc}')
    return 'tokyo'
