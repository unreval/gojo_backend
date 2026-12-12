"""Weather cache, schedule wording, revision, and chat prompt."""
import ast
import inspect
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from config import CN_TZ


def _response(payload):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    return Response()


def _payload(day='2026-12-12', probs=None, current_code=61, current_temp=8,
             daily_code=61, tmax=12, tmin=4, hourly_code=1):
    chosen = probs or {}
    hours, temps, rain, codes = [], [], [], []
    for hour in range(24):
        hours.append(f'{day}T{hour:02d}:00')
        temps.append(10)
        rain.append(chosen.get(hour, 0))
        codes.append(hourly_code)
    return {
        'utc_offset_seconds': 32400,
        'current': {
            'time': f'{day}T14:00',
            'temperature_2m': current_temp,
            'weather_code': current_code,
        },
        'hourly': {
            'time': hours,
            'temperature_2m': temps,
            'precipitation_probability': rain,
            'weather_code': codes,
        },
        'daily': {
            'time': [day],
            'weather_code': [daily_code],
            'temperature_2m_max': [tmax],
            'temperature_2m_min': [tmin],
            'precipitation_probability_max': [max(rain) if rain else 0],
        },
    }


def _clear_weather():
    import weather
    with weather._LOCK:
        weather._CACHE.clear()


def _seed(day='2026-12-12', **kwargs):
    import weather
    parsed = weather._parse_forecast(_payload(day, **kwargs))
    assert parsed is not None
    with weather._LOCK:
        weather._CACHE['tokyo'] = (datetime.now(CN_TZ), parsed)
    return parsed


@pytest.fixture(autouse=True)
def _isolated_cache():
    _clear_weather()
    yield
    _clear_weather()


def test_parsed_times_are_aware_and_one_hour_behind_in_china():
    import weather
    parsed = weather._parse_forecast(_payload())
    slot = next(item for item in parsed['hourly'] if item['time'].hour == 15)
    assert slot['time'].tzinfo is not None
    assert slot['time'].utcoffset() == timedelta(seconds=32400)
    assert slot['time'].astimezone(CN_TZ).hour == 14


@pytest.mark.parametrize('code, label', [
    (0, '晴'), (1, '大致晴'), (2, '多云'), (3, '阴'),
    (45, '雾'), (48, '雾'),
    (51, '毛毛雨'), (53, '毛毛雨'), (55, '毛毛雨'), (56, '毛毛雨'), (57, '毛毛雨'),
    (61, '小雨'), (63, '中雨'), (65, '大雨'),
    (66, '冻雨'), (67, '冻雨'),
    (71, '雪'), (73, '雪'), (75, '雪'), (77, '雪'),
    (80, '阵雨'), (81, '阵雨'), (82, '阵雨'),
    (85, '阵雪'), (86, '阵雪'),
    (95, '雷雨'), (96, '雷雨'), (99, '雷雨'),
    (4, None), (50, None), (100, None),
])
def test_weather_codes(code, label):
    import weather
    assert weather.weather_label(code) == label


def test_unknown_code_is_absent_from_text():
    import weather
    parsed = weather._parse_forecast(_payload(
        current_code=4, daily_code=4, hourly_code=4))
    now = datetime(2026, 12, 12, 14, tzinfo=CN_TZ)
    assert weather.day_summary(parsed, date(2026, 12, 12)) is None
    assert weather.format_now_text(parsed, 'tokyo', now) == ''


def test_refresh_failure_keeps_previous_cache(monkeypatch):
    import weather
    calls = {'n': 0}

    def fake_get(*_args, **_kwargs):
        calls['n'] += 1
        if calls['n'] == 1:
            return _response(_payload())
        raise RuntimeError('offline')

    monkeypatch.setattr(weather.requests, 'get', fake_get)
    assert weather.refresh('tokyo') is True
    first = weather.get_cached('tokyo')
    assert weather.refresh('tokyo') is False
    assert weather.get_cached('tokyo') == first
    assert '小雨' == weather.weather_label(first['current']['weather_code'])


def test_get_cached_expires_after_six_hours():
    import weather
    parsed = weather._parse_forecast(_payload())
    now = datetime(2026, 12, 12, 18, tzinfo=CN_TZ)
    with weather._LOCK:
        weather._CACHE['tokyo'] = (now - timedelta(hours=6), parsed)
    assert weather.get_cached('tokyo', now) is not None
    with weather._LOCK:
        weather._CACHE['tokyo'] = (now - timedelta(hours=6, seconds=1), parsed)
    assert weather.get_cached('tokyo', now) is None


def test_get_cached_never_calls_requests(monkeypatch):
    import weather

    def boom(*_args, **_kwargs):
        raise AssertionError('get_cached called requests.get')

    monkeypatch.setattr(weather.requests, 'get', boom)
    assert weather.get_cached('tokyo', datetime(2026, 12, 12, tzinfo=CN_TZ)) is None


def test_unknown_city_refresh_returns_false(monkeypatch):
    import weather
    monkeypatch.setattr(weather.requests, 'get', lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError('unknown city must not fetch')))
    assert weather.refresh('atlantis') is False


def test_current_city_reads_provenance_or_tokyo(monkeypatch):
    import weather
    cursor = type('Cur', (), {})()
    cursor.closed = False

    class Conn:
        def cursor(self):
            return cursor

        def close(self):
            return None

    cursor.execute = lambda *_a, **_k: None
    cursor.close = lambda: None
    cursor.fetchone = lambda: ('Osaka',)
    monkeypatch.setattr('db.get_conn', lambda: Conn())
    assert weather.current_city('gojo', 'u', date(2026, 12, 12)) == 'osaka'
    cursor.fetchone = lambda: None
    assert weather.current_city('gojo', 'u', date(2026, 12, 12)) == 'tokyo'


def test_default_weather_characters_exclude_minato():
    from config import WEATHER_CHARACTERS
    assert WEATHER_CHARACTERS == frozenset({'gojo', 'geto'})


def _capture_generation(monkeypatch):
    import schedule_engine
    captured = {}
    saved = {}

    monkeypatch.setattr(schedule_engine.db_schedule, 'has_schedule', lambda *_a, **_k: False)
    monkeypatch.setattr(schedule_engine.db_schedule, 'get_recent_schedule_history',
                        lambda *_a, **_k: [])
    monkeypatch.setattr(schedule_engine, 'get_character',
                        lambda _cid: {'name': '五条', 'core_prompt': '人设'})
    monkeypatch.setattr(schedule_engine, 'load_core', lambda _cid: {})
    monkeypatch.setattr(schedule_engine, 'get_rhythm_text', lambda _cid: '')
    monkeypatch.setattr(schedule_engine, '_fetch_real_places', lambda *_a, **_k: [])
    monkeypatch.setattr(schedule_engine.random, 'random', lambda: 0.5)

    def save(*_args, **kwargs):
        saved['provenance'] = kwargs.get('provenance')
        return [{'id': 1}]

    monkeypatch.setattr(schedule_engine.db_schedule, 'save_canonical_schedule', save)

    class Messages:
        def create(self, **kwargs):
            captured['prompt'] = kwargs['messages'][0]['content']
            return object()

    class Client:
        def __init__(self):
            self.messages = Messages()

    monkeypatch.setattr(schedule_engine, 'get_anthropic', lambda: Client())
    monkeypatch.setattr(
        'ai_client.extract_text',
        lambda _resp: (
            '{"schedule":[{"start_time":"09:00","end_time":"10:00","title":"备课",'
            '"location":"学校办公室","note":"改了一会作业","category":"routine",'
            '"fixedness":"flexible","reply_state":"soft_busy"}]}'
        ),
    )
    return schedule_engine, captured, saved


def test_schedule_prompt_includes_cached_weather(monkeypatch):
    import weather
    schedule_engine, captured, saved = _capture_generation(monkeypatch)
    _seed(probs={9: 10, 15: 80, 21: 20})
    monkeypatch.setattr(weather.requests, 'get', lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError('cached schedule generation must not fetch')))
    result = schedule_engine.generate_daily_schedule(
        'gojo', 'user', target_date=date(2026, 12, 12))
    assert result == [{'id': 1}]
    assert '【当天天气（东京，真实预报）】' in captured['prompt']
    assert '小雨，最高12°C，最低4°C' in captured['prompt']
    assert saved['provenance']['city'] == 'tokyo'
    assert saved['provenance']['source'] == 'daily_schedule_generation'


def test_schedule_survives_when_refresh_raises(monkeypatch):
    import weather
    schedule_engine, captured, saved = _capture_generation(monkeypatch)

    def boom(_city):
        raise RuntimeError('down')

    monkeypatch.setattr(weather, 'refresh', boom)
    result = schedule_engine.generate_daily_schedule(
        'gojo', 'user', target_date=date(2026, 12, 12))
    assert result == [{'id': 1}]
    assert '【当天天气' not in captured['prompt']
    assert saved['provenance']['city'] == 'tokyo'


def _planned(start, end, **kw):
    return {
        'id': kw.get('eid', 7),
        'title': kw.get('title', '公园走走'),
        'fixedness': kw.get('fixedness', 'optional'),
        'status': 'planned',
        'revision': 1,
        'planned_start_at': start,
        'planned_end_at': end,
        'planned_place': kw.get('place'),
        'reply_state': 'free',
        'category': 'leisure',
        'location': '',
        'start_time': '14:00',
        'end_time': '15:00',
        'actual_start_at': None,
        'actual_end_at': None,
    }


def _run_revision(monkeypatch, event, now, prob=80, cached=True, character='gojo'):
    import schedule_revision
    import weather
    if cached:
        # 14:00 CN is 15:00 in Tokyo. Put the probability on that hour.
        tokyo_hour = (event['planned_start_at'].astimezone(
            timezone(timedelta(hours=9)))).hour
        _seed(day=event['planned_start_at'].astimezone(CN_TZ).date().isoformat(),
              probs={9: 0, 15: 0, 21: 0, tokyo_hour: prob})
    monkeypatch.setattr(weather, 'current_city', lambda *_a, **_k: 'tokyo')
    monkeypatch.setattr(weather.requests, 'get', lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError('schedule_revision called requests.get')))
    monkeypatch.setattr(schedule_revision, '_get_today_events', lambda *_a, **_k: [event])
    committed = {}

    def commit(_cid, _uid, intent, _now):
        committed['intent'] = intent
        return {'ok': True}

    monkeypatch.setattr(schedule_revision, '_commit', commit)
    results = schedule_revision.revise_schedule(character, 'user', now)
    return results, committed


def test_weather_cancels_optional_park(monkeypatch):
    now = datetime(2026, 12, 12, 12, tzinfo=CN_TZ)
    event = _planned(now + timedelta(hours=2), now + timedelta(hours=3),
                     place={'verified_category': 'park'})
    results, committed = _run_revision(monkeypatch, event, now, prob=80)
    assert [(item['rule'], item['action']) for item in results] == [('weather', 'cancel')]
    assert committed['intent']['reason'] == 'weather'


def test_weather_leaves_flexible_park(monkeypatch):
    now = datetime(2026, 12, 12, 12, tzinfo=CN_TZ)
    event = _planned(now + timedelta(hours=2), now + timedelta(hours=3),
                     fixedness='flexible', place={'verified_category': 'park'})
    results, committed = _run_revision(monkeypatch, event, now, prob=80)
    assert results == []
    assert committed == {}


def test_weather_leaves_optional_cafe(monkeypatch):
    now = datetime(2026, 12, 12, 12, tzinfo=CN_TZ)
    event = _planned(now + timedelta(hours=2), now + timedelta(hours=3),
                     place={'verified_category': 'cafe'})
    results, _committed = _run_revision(monkeypatch, event, now, prob=80)
    assert results == []


def test_weather_cancels_untitled_walk(monkeypatch):
    now = datetime(2026, 12, 12, 12, tzinfo=CN_TZ)
    event = _planned(now + timedelta(hours=2), now + timedelta(hours=3),
                     title='河边散步', place=None)
    results, committed = _run_revision(monkeypatch, event, now, prob=80)
    assert results[0]['action'] == 'cancel'
    assert committed['intent']['reason'] == 'weather'


def test_weather_leaves_light_rain(monkeypatch):
    now = datetime(2026, 12, 12, 12, tzinfo=CN_TZ)
    event = _planned(now + timedelta(hours=2), now + timedelta(hours=3),
                     place={'verified_category': 'park'})
    results, _committed = _run_revision(monkeypatch, event, now, prob=50)
    assert results == []


def test_weather_leaves_event_seven_hours_away(monkeypatch):
    now = datetime(2026, 12, 12, 10, tzinfo=CN_TZ)
    event = _planned(now + timedelta(hours=7), now + timedelta(hours=8),
                     place={'verified_category': 'park'})
    results, _committed = _run_revision(monkeypatch, event, now, prob=80)
    assert results == []


def test_weather_rule_skips_without_cache(monkeypatch):
    import schedule_revision
    now = datetime(2026, 12, 12, 12, tzinfo=CN_TZ)
    event = _planned(now + timedelta(hours=2), now + timedelta(hours=3),
                     place={'verified_category': 'park'})
    results, _committed = _run_revision(monkeypatch, event, now, cached=False)
    assert results == []
    assert schedule_revision._rule_weather([event], 'gojo', 'user', now) is None


def test_weather_rule_skips_character_outside_the_list(monkeypatch):
    now = datetime(2026, 12, 12, 12, tzinfo=CN_TZ)
    event = _planned(now + timedelta(hours=2), now + timedelta(hours=3),
                     place={'verified_category': 'park'})
    results, _committed = _run_revision(monkeypatch, event, now, character='minato')
    assert results == []


def test_weather_reason_is_registered():
    from schedule_contract import REVISION_REASONS
    import schedule_revision
    assert 'weather' in REVISION_REASONS
    assert schedule_revision.RULE_WEATHER in REVISION_REASONS


def test_revision_source_does_not_fetch():
    import schedule_revision
    source = inspect.getsource(schedule_revision)
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name != 'requests' for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module != 'requests'
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr != 'refresh'


def test_tick_refreshes_each_city_once(monkeypatch):
    import diary_scheduler
    import weather
    calls = []
    monkeypatch.setattr(diary_scheduler, '_get_active_character_ids',
                        lambda: ['gojo', 'minato'])
    monkeypatch.setattr(diary_scheduler, '_maybe_prefetch_pois', lambda: None)
    for name in ('generate_schedule', 'revise_schedule', 'write_diary',
                 'peek_diary', 'react_to_comments'):
        monkeypatch.setattr(diary_scheduler, '_maybe_' + name, lambda _cid: None)

    def current_city(character_id, _user_id, _day):
        return {'gojo': 'tokyo', 'geto': 'osaka'}.get(character_id, 'tokyo')

    def refresh(city):
        calls.append(city)
        if city == 'osaka':
            raise RuntimeError('down')
        return True

    monkeypatch.setattr(weather, 'current_city', current_city)
    monkeypatch.setattr(weather, 'refresh', refresh)
    diary_scheduler._tick()
    assert calls == ['osaka', 'tokyo']


def _prompt_stack(monkeypatch):
    import context_layer
    from memory_authority import AUTHORITY
    import prompt
    now = datetime(2026, 10, 1, 5, 30, tzinfo=timezone.utc)
    values = (
        ('get_character', {'core_prompt': 'CORE-PERSONA'}),
        ('load_canon_lock', 'CANON-LOCK'),
        ('get_first_interaction_days', 20),
        ('_accounts_block', ''),
        ('retrieve_character_memory', []),
        ('get_recent_openings', []),
        ('get_last_assistant_reply', ''),
        ('get_period_context', ''),
        ('get_long_memory', []),
        ('get_bond_memories', []),
    )
    for name, value in values:
        monkeypatch.setattr(prompt, name, lambda *_a, _value=value, **_k: _value)
    monkeypatch.setattr(
        'memory_authority.filter_recall_authority',
        lambda result, *_a, **_k: result)
    current = dict(
        cognitive_prompt_text='\nCRITICAL-JUDGMENT\n',
        pinned_prompt_text='\nPINNED-ITEM\n',
        summary_prompt_text='\nSUMMARY-ITEM\n',
        episode_prompt_text='\nEPISODE-ITEM\n')
    monkeypatch.setattr(context_layer, 'revalidate_pack_blocks', lambda *_a, **_k: current)
    monkeypatch.setattr(
        'db_schedule.format_world_prompt',
        lambda *_a, **_k: ('\nSCHEDULE-READING\n', {}))
    recall = dict(facts=[dict(
        content='RECALL-TEA', authority=AUTHORITY, category='偏好',
        timestamp=now, bonds=[])], loose_bonds=[], tolds=[])
    pack = context_layer.ChatContextPack(
        support_ready=True, recall_ready=True, recall_result=recall,
        temporal_snapshot=dict(now_utc=now, has_history=False),
        relationship_prompt_text='\nCRITICAL-RELATIONSHIP\n',
        temporal_text='STALE-TIME', schedule_text='STALE-SCHEDULE',
        lore_text='\nLORE-ITEM\n', anti_repeat_text='\nANTI-REPEAT\n')
    return prompt, pack


def test_chat_prompt_puts_cached_weather_only_in_dynamic_tail(monkeypatch):
    import weather
    prompt, pack = _prompt_stack(monkeypatch)
    _seed(day='2026-10-01', probs={9: 10, 15: 70, 21: 5}, current_temp=8)
    monkeypatch.setattr(weather, 'current_city', lambda *_a, **_k: 'tokyo')
    monkeypatch.setattr(weather.requests, 'get', lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError('chat path called requests.get')))
    blocks = prompt.build_system_blocks('u', 'gojo', '茶', context_pack=pack)
    assert '【你所在城市此刻的天气（东京，真实）】' in blocks[2]['text']
    assert '现在大致晴，10°C。今天接下来：下午降雨概率70%。' in blocks[2]['text']
    assert '【你所在城市此刻的天气' not in blocks[0]['text']
    assert '【你所在城市此刻的天气' not in blocks[1]['text']
    assert blocks[0]['cache_control'] == {'type': 'ephemeral'}
    assert blocks[1]['cache_control'] == {'type': 'ephemeral'}
    assert 'cache_control' not in blocks[2]
    assert blocks[2]['text'].rstrip().endswith('系统触发语只负责执行。')


def test_chat_prompt_without_cache_matches_weather_disabled(monkeypatch):
    import weather
    from config import WEATHER_CHARACTERS
    prompt, pack = _prompt_stack(monkeypatch)
    monkeypatch.setattr(weather.requests, 'get', lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError('chat path called requests.get')))
    monkeypatch.setattr(weather, 'current_city', lambda *_a, **_k: 'tokyo')
    monkeypatch.setattr('config.WEATHER_CHARACTERS', frozenset())
    disabled = prompt.build_system_blocks('u', 'gojo', '茶', context_pack=pack)
    monkeypatch.setattr('config.WEATHER_CHARACTERS', WEATHER_CHARACTERS)
    _clear_weather()
    plain = prompt.build_system_blocks('u', 'gojo', '茶', context_pack=pack)
    assert [block['text'] for block in disabled] == [block['text'] for block in plain]
    assert '【你所在城市此刻的天气' not in plain[2]['text']
    assert plain[2]['text'].rstrip().endswith('系统触发语只负责执行。')


def _manual_forecast(hourly, current=None):
    return {'hourly': hourly, 'current': current}


def _cn_slot(hour, code, temp, probability):
    return {
        'time': datetime(2026, 12, 12, hour, tzinfo=CN_TZ),
        'weather_code': code,
        'temperature_2m': temp,
        'precipitation_probability': probability,
    }


def test_format_now_uses_the_hour_that_contains_now():
    import weather
    now = datetime(2026, 12, 12, 20, 30, tzinfo=CN_TZ)
    forecast = _manual_forecast(
        [_cn_slot(20, 61, 9, 10)],
        current={
            'time': datetime(2026, 12, 12, 8, tzinfo=CN_TZ),
            'weather_code': 3,
            'temperature_2m': 14,
        })
    text = weather.format_now_text(forecast, 'tokyo', now)
    assert '现在小雨，9°C' in text
    assert '14' not in text
    assert text.endswith('聊到天气、出门、穿衣时照实说；不要主动播报天气。')


def test_format_now_uses_current_within_one_hour_when_the_hour_is_missing():
    import weather
    now = datetime(2026, 12, 12, 15, 30, tzinfo=CN_TZ)
    forecast = _manual_forecast(
        [],
        current={
            'time': now - timedelta(minutes=30),
            'weather_code': 3,
            'temperature_2m': 14,
        })
    text = weather.format_now_text(forecast, 'tokyo', now)
    assert '现在阴，14°C' in text


def test_format_now_is_empty_when_current_is_three_hours_away():
    import weather
    now = datetime(2026, 12, 12, 18, tzinfo=CN_TZ)
    forecast = _manual_forecast(
        [],
        current={
            'time': now - timedelta(hours=3),
            'weather_code': 3,
            'temperature_2m': 14,
        })
    assert weather.format_now_text(forecast, 'tokyo', now) == ''


def test_format_now_ignores_rain_hours_that_already_ended():
    import weather
    now = datetime(2026, 12, 12, 16, tzinfo=CN_TZ)
    hourly = [_cn_slot(hour, 61, 9, 10) for hour in range(24)]
    hourly[13]['precipitation_probability'] = 80
    text = weather.format_now_text(_manual_forecast(hourly), 'tokyo', now)
    assert '现在小雨，9°C' in text
    assert '今天接下来：不太会下雨。' in text
    assert '80' not in text
    assert '下午' not in text
