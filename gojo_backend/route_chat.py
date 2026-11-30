"""聊天路由：/chat/text /chat/story /chat/proactive /chat/voice_text /chat/voice_story /chat/voice/proactive /transcribe

★ 本版改动（prompt 缓存）：
  - system 改用 build_system_blocks()，返回带 cache_control 的分段数组
  - 场景补充文字（故事模式/语音通话等）必须走 extra_suffix 参数传入，
    绝不能写成 build_system_blocks(...) + '字符串'（列表加字符串会直接 TypeError 崩溃）
  - 每次调用后 log_cache_usage 打印缓存命中，部署后看日志即可确认省了多少

★ Generator 协议：
  - 非流式聊天请求优先使用 GenerationEnvelope JSON Schema；旧 SDK/API 不支持时回退到提示协议。
  - 安全纯文本可作为单气泡显示，zh 留空；语义错误最多修复一次，格式错误不重复生成。

★ 记账升级：/chat/text 里,LLM 返回 pending_transaction 时,后端只透传给前端(不写库),
  由前端确认卡引导用户核对后再 POST /accounting/records 落库。其他 handler 一律不做记账检测。

★ v4 感情判断接入（本次改动）：
  - _fire_and_forget_relationship_update 改用 sys.stderr 直写 + flush，
    避免 uvicorn/Docker 里子线程 print 被 stdout buffer 吞掉（无法诊断问题）。
  - 传 character_core_snippet（core_prompt 前 300 字）+ recent_context（最近 6 轮对话）
    给 Observer，让它判断短消息（"哈哈"、"嗯"）时有上下文可参考，判断质量提升一大档。
  - 输出精简为一行 done 汇总，不再刷屏 state summary。
  - 参数通过 threading args= 传入，避免闭包读被 handler return 后的变量。
  - 修复原实现里 `except Exception:` 后 `print({e})` 但 e 未定义的 bug。
"""
from datetime import datetime, timezone
from contextvars import ContextVar
import copy
import hashlib
import json
import os
import re
import time
import unicodedata
import uuid
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from config import (
    EMOTIONS, TTS_PROVIDER, DEFAULT_CHARACTER_ID, MODEL_MAIN, MODEL_JP_AUX,
    PROVIDER_TRANSPORT_ATTEMPTS, PROVIDER_TRANSPORT_BACKOFF_SECONDS,
    GENERATION_JSON_SCHEMA, GENERATION_SCHEMA_PROBE_TIMEOUT,
)
from utils import (
    ingest_model_output, sanitize_user_reply, contains_offline_marker,
    finalize_user_messages, classify_reply_content, has_japanese_kana,
    has_visible_text, valid_reply_msg, commit_ready_msgs, msg_has_json_debris,
)
from generation_contract import (
    degraded_reply, generation_schema, rejection_reason,
)
from ai_client import extract_text, fold_system_into_messages, get_anthropic
from provider_error import diagnostics as provider_diagnostics
from provider_error import call_with_transport_retry, is_auth_error, retry_delay_seconds
from context_budget import estimate_tokens
from tts import tts_to_b64, transcribe_audio_b64
from prompt import build_system_blocks, log_cache_usage
from user_memory import (
    save_short_memory, save_user_short_memory_once, get_short_memory,
    update_chat_days, SHORT_MEMORY_MAX,
)
from memory_jobs import enqueue_private_extraction
from temporal_awareness import (
    find_reply_calendar_conflict, get_temporal_snapshot, record_assistant_message,
    record_turn, record_user_message,
)
from characters import get_character

router = APIRouter()
_schema_unavailable_models = set()
_provider_call_counter = ContextVar('provider_call_counter', default=None)
THINK_TOKEN_HEADROOM = 250


def _provider_create(**kwargs):
    counter = _provider_call_counter.get()
    if counter is not None:
        counter[0] += 1
    return get_anthropic(max_retries=1).messages.create(**kwargs)


def _schema_probe_timed_out(exc):
    """A schema-probe timeout is a capability miss for this model."""
    name = type(exc).__name__
    return isinstance(exc, TimeoutError) or name in (
        'APITimeoutError', 'Timeout', 'TimeoutException',
        'ConnectTimeout', 'ReadTimeout', 'WriteTimeout', 'PoolTimeout',
    )


def _create_json_resilient(model, max_tokens, system_blocks, messages):
    """Bound transport retries separately from semantic repair.

    A relay 503 is a transport failure, not a semantic one, so it must not
    consume the two-attempt semantic repair budget. ``is_retryable_transport``
    excludes ambiguous read/write failures from this outer retry layer.
    The SDK retains its own retries, including timeouts. The wait is short;
    durable jobs keep using the much longer ``retry_delay_seconds``.
    """
    def _log_retry(attempt, delay, exc):
        print(f'[generation] transport retry {attempt}/'
              f'{PROVIDER_TRANSPORT_ATTEMPTS - 1} after {delay:.2f}s '
              f'status={getattr(exc, "status_code", None) or "-"}')

    return call_with_transport_retry(
        lambda: _create_json(model, max_tokens, system_blocks, messages),
        attempts=PROVIDER_TRANSPORT_ATTEMPTS,
        backoff_seconds=PROVIDER_TRANSPORT_BACKOFF_SECONDS,
        on_retry=_log_retry)


_CAPTURE_NAME = re.compile(r'^\d{8}T\d+_[0-9a-f]{8}\.json$')
_USAGE_KEYS = (
    'input_tokens', 'output_tokens',
    'cache_creation_input_tokens', 'cache_read_input_tokens',
)


def _prompt_capture_enabled():
    return bool((os.environ.get('PROMPT_CAPTURE_DIR') or '').strip())


def _prompt_capture_keep():
    raw = os.environ.get('PROMPT_CAPTURE_KEEP', '200')
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 200
    return value if value >= 0 else 200


def _prompt_capture_failed(exc):
    """One line, exception type only. Never print prompt or reply text."""
    print(f'[prompt_capture] failed {type(exc).__name__}')


def _usage_fields(usage):
    if usage is None:
        return None
    found = {}
    for key in _USAGE_KEYS:
        if isinstance(usage, dict):
            value = usage.get(key)
        else:
            value = getattr(usage, key, None)
        if value is not None:
            found[key] = value
    return found or None


def _prompt_capture_begin(model, max_tokens, system_blocks, messages):
    """Snapshot the request before folding. No-op unless PROMPT_CAPTURE_DIR is set."""
    if not _prompt_capture_enabled():
        return None
    try:
        import ai_client
        return {
            'started': time.perf_counter(),
            'model': model,
            'max_tokens': max_tokens,
            'system_blocks': copy.deepcopy(system_blocks),
            'messages': copy.deepcopy(messages),
            'fold_system_into_messages': bool(ai_client.FOLD_SYSTEM_INTO_MESSAGES),
        }
    except Exception as exc:
        _prompt_capture_failed(exc)
        return None


def _prompt_capture_prune(directory, keep):
    entries = []
    with os.scandir(directory) as scan:
        for entry in scan:
            if entry.is_file() and _CAPTURE_NAME.match(entry.name):
                entries.append((entry.stat().st_mtime_ns, entry.name, entry.path))
    entries.sort()
    extra = len(entries) - keep
    for _, _, path in entries[:extra if extra > 0 else 0]:
        os.remove(path)


def _prompt_capture_finish(
    capture, *, raw=None, response=None, error_type=None,
    schema_used=False, schema_unsupported_fallback=False,
    schema_empty_fallback=False, output_config=None,
):
    if not capture or not _prompt_capture_enabled():
        return
    temporary = None
    try:
        directory = os.environ.get('PROMPT_CAPTURE_DIR').strip()
        os.makedirs(directory, exist_ok=True)
        document = {
            'captured_at': datetime.now(timezone.utc).isoformat(),
            'model': capture['model'],
            'max_tokens': capture['max_tokens'],
            'system_blocks': capture['system_blocks'],
            'messages': capture['messages'],
            'fold_system_into_messages': capture['fold_system_into_messages'],
            'output_config': output_config if schema_used else None,
            'schema_used': bool(schema_used),
            'schema_unsupported_fallback': bool(schema_unsupported_fallback),
            'schema_empty_fallback': bool(schema_empty_fallback),
            'raw': raw,
            'response_model': getattr(response, 'model', None) if response is not None else None,
            'stop_reason': getattr(response, 'stop_reason', None) if response is not None else None,
            'usage': _usage_fields(getattr(response, 'usage', None) if response is not None else None),
            'elapsed_seconds': time.perf_counter() - capture['started'],
            'error_type': error_type,
        }
        payload = json.dumps(document, ensure_ascii=False, default=str)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
        digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()[:8]
        path = os.path.join(directory, f'{stamp}_{digest}.json')
        temporary = path + '.tmp'
        with open(temporary, 'w', encoding='utf-8') as handle:
            handle.write(payload)
        os.replace(temporary, path)
        temporary = None
        _prompt_capture_prune(directory, _prompt_capture_keep())
    except Exception as exc:
        if temporary:
            try:
                os.remove(temporary)
            except OSError:
                pass
        _prompt_capture_failed(exc)


def _create_json(model, max_tokens, system_blocks, messages):
    """Request one GenerationEnvelope; fall back only if schema is unsupported."""
    capture = _prompt_capture_begin(model, max_tokens, system_blocks, messages)
    system_blocks, messages = fold_system_into_messages(system_blocks, messages)
    kwargs = dict(
        model=model,
        max_tokens=max_tokens,
        system=system_blocks,
        messages=messages,
    )
    schema_used = False
    schema_unsupported_fallback = False
    schema_empty_fallback = False
    sent_output_config = None
    if GENERATION_JSON_SCHEMA and model not in _schema_unavailable_models:
        sent_output_config = {'format': {
            'type': 'json_schema',
            'schema': generation_schema(),
        }}
        try:
            response = _provider_create(
                **kwargs,
                timeout=GENERATION_SCHEMA_PROBE_TIMEOUT,
                output_config=sent_output_config,
            )
        except Exception as exc:
            detail = str(exc).lower()
            unsupported = (
                (isinstance(exc, TypeError) and 'output_config' in detail)
                or (getattr(exc, 'status_code', None) == 400
                    and any(token in detail for token in (
                        'output_config', 'json_schema', 'schema')))
                or _schema_probe_timed_out(exc)
            )
            if not unsupported:
                _prompt_capture_finish(capture, error_type=type(exc).__name__)
                raise
            schema_unsupported_fallback = True
            _schema_unavailable_models.add(model)
            print(f'[generation] schema unavailable model={model} '
                  f'error_type={type(exc).__name__}; using prompt contract')
            response = _provider_create(**kwargs)
        else:
            if not extract_text(response).strip():
                schema_empty_fallback = True
                _schema_unavailable_models.add(model)
                print(f'[generation] schema returned empty model={model}; '
                      f'using prompt contract')
                response = _provider_create(**kwargs)
            else:
                schema_used = True
    else:
        response = _provider_create(**kwargs)
    raw = extract_text(response).strip()
    _prompt_capture_finish(
        capture, raw=raw, response=response,
        schema_used=schema_used,
        schema_unsupported_fallback=schema_unsupported_fallback,
        schema_empty_fallback=schema_empty_fallback,
        output_config=sent_output_config,
    )
    return raw, response


_TRACE_REF_CHARS = 24
_TRACE_TOKEN_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$')
_TRACE_OUTCOMES = {
    'accepted', 'parse_invalid', 'candidate_rejected', 'provider_error',
}
_TRACE_RETRY_REASONS = {
    'parse_invalid',
    'plaintext_verbal',
    'missing_messages',
    'malformed_json',
    'jp_equals_zh_verbal',
    'zh_contains_kana',
    'jp_not_japanese',
    'invalid_message_field',
    'provider_error',
    'candidate_rejected',
    'tomorrow_noon_rewritten_as_today',
    'past_noon_used_as_future_deadline',
    'active_event_completion_claim_without_intent',
    'schedule_change_claim_without_intent',
    'fixed_future_event_conflict',
    'fixed_event_requires_external_override',
    'insert_start_not_future',
    'insert_overlaps_active_event',
    'active_event_requires_explicit_transition',
    'current_clock_phase_conflict',
    'bilingual_numeric_anchor_mismatch',
    'temporal_prompt_marker_echo',
    'time_word_contradiction',
    'negation_polarity_mismatch',
    'number_value_mismatch',
}
_TRACE_PROVIDERS = {'anthropic'}
_TRACE_MESSAGE_ROLES = {'user', 'assistant'}
_TRACE_BLOCK_TYPES = {'text'}
_TRACE_EVENT_STATUSES = {'planned', 'active', 'completed', 'cancelled'}
_TRACE_REPLY_STATES = {'free', 'soft_busy', 'hard_busy'}
_TRACE_PHASE_KINDS = {
    'activity', 'appointment', 'commute', 'errand', 'exercise', 'leisure',
    'meal', 'meeting', 'rest', 'routine', 'sleep', 'study', 'travel', 'work',
}
_TRACE_SCORE_MODES = {'semantic_lexical', 'lexical_only', 'recent_safety'}
_TRACE_STOP_REASONS = {
    'end_turn', 'max_tokens', 'stop_sequence', 'tool_use', 'pause_turn',
    'refusal',
}


def _trace_ref(value):
    """Return a stable, fixed-length correlation ref without logging an ID."""
    if isinstance(value, str):
        raw = value
    elif isinstance(value, int) and not isinstance(value, bool):
        raw = str(value)
    else:
        return None
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:_TRACE_REF_CHARS]


def _trace_enum(value, allowed):
    if not isinstance(value, str):
        return None
    return value if value in allowed else 'unknown'


def _trace_token(value):
    """Keep bounded provider identifiers, hash anything outside that grammar."""
    if not isinstance(value, str):
        return None
    if _TRACE_TOKEN_RE.fullmatch(value):
        return value
    return _trace_ref(value)


def _trace_number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


def _trace_error_type(error):
    if error is None:
        return None
    try:
        name = type(error).__name__
    except Exception:
        return 'unknown'
    return name if _TRACE_TOKEN_RE.fullmatch(name) else 'unknown'


def _provider_base_url():
    try:
        return get_anthropic(max_retries=1).base_url
    except Exception:
        return None


def _trace_chars(value):
    try:
        return len(value) if isinstance(value, str) else 0
    except Exception:
        return 0


def _trace_system_blocks(system_blocks):
    blocks = []
    for index, block in enumerate(system_blocks or []):
        if isinstance(block, dict):
            blocks.append({
                'index': index,
                'type': _trace_enum(block.get('type'), _TRACE_BLOCK_TYPES) or 'unknown',
                'chars': _trace_chars(block.get('text')),
                'local_token_estimate': estimate_tokens(block.get('text'))
                if isinstance(block.get('text'), str) else 0,
                'fingerprint': _trace_ref(block.get('text')),
                'cache_control': bool(block.get('cache_control')),
            })
        else:
            blocks.append({
                'index': index,
                'type': 'unknown',
                'chars': _trace_chars(block),
                'local_token_estimate': estimate_tokens(block) if isinstance(block, str) else 0,
                'fingerprint': _trace_ref(block),
                'cache_control': False,
            })
    return blocks


def _trace_messages(messages):
    rows = []
    for index, message in enumerate(messages or []):
        if isinstance(message, dict):
            role = _trace_enum(message.get('role'), _TRACE_MESSAGE_ROLES) or 'unknown'
            content = message.get('content')
        else:
            role = 'unknown'
            content = None
        rows.append({
            'index': index,
            'role': role,
            'chars': _trace_chars(content),
            'local_token_estimate': estimate_tokens(content) if isinstance(content, str) else 0,
        })
    return rows


def _trace_selected_episodes(context_pack):
    selected = []
    try:
        items = list(getattr(context_pack, 'items', None) or [])
    except Exception:
        items = []
    for item in items:
        try:
            item_type = getattr(item, 'item_type', None)
        except Exception:
            continue
        if item_type != 'episodic_memory':
            continue
        try:
            metadata = getattr(item, 'metadata', None) or {}
        except Exception:
            metadata = {}
        raw = metadata.get('raw') if isinstance(metadata, dict) else {}
        raw = raw if isinstance(raw, dict) else {}
        try:
            source_count = len(getattr(item, 'source_event_ids', None) or ())
        except Exception:
            source_count = 0
        try:
            item_id = getattr(item, 'item_id', None)
            injected_text = getattr(item, 'text', None)
        except Exception:
            item_id = None
            injected_text = None
        selected.append({
            'episode_ref': _trace_ref(
                raw.get('episode_id') or raw.get('id') or item_id),
            'final_score': _trace_number(raw.get('score')),
            'semantic_score': _trace_number(raw.get('semantic_score')),
            'lexical_score': _trace_number(raw.get('lexical_score')),
            'score_mode': _trace_enum(raw.get('score_mode'), _TRACE_SCORE_MODES),
            'source_count': source_count,
            'injected_chars': _trace_chars(injected_text),
        })
    return selected


def _trace_schedule_context(context_pack):
    try:
        items = list(getattr(context_pack, 'items', None) or [])
    except Exception:
        items = []
    schedule_items = []
    for item in items:
        try:
            if getattr(item, 'item_type', None) == 'schedule':
                schedule_items.append(item)
        except Exception:
            continue
    if not schedule_items:
        return {'injected': False}
    try:
        metadata = getattr(schedule_items[-1], 'metadata', None) or {}
    except Exception:
        metadata = {}
    metadata = metadata if isinstance(metadata, dict) else {}
    return {
        'injected': True,
        'block_count': len(schedule_items),
        'chars': sum(_trace_chars(getattr(item, 'text', None)) for item in schedule_items),
        'event_ref': _trace_ref(metadata.get('event_id')),
        'event_revision': _trace_number(metadata.get('event_revision')),
        'event_status': _trace_enum(metadata.get('event_status'), _TRACE_EVENT_STATUSES),
        'phase_ref': _trace_ref(metadata.get('phase_id')),
        'phase_status': _trace_enum(metadata.get('phase_status'), _TRACE_EVENT_STATUSES),
        'phase_kind': _trace_enum(metadata.get('phase_kind'), _TRACE_PHASE_KINDS),
        'reply_state': _trace_enum(metadata.get('reply_state'), _TRACE_REPLY_STATES),
    }


def _trace_context_allocation(context_pack):
    try:
        allocation = getattr(context_pack, 'allocation', None) or {}
    except Exception:
        allocation = {}
    if not isinstance(allocation, dict):
        return {}
    return {
        channel: _trace_number(allocation.get(channel))
        for channel in (
            'hot', 'pinned', 'summary', 'recall', 'relationship', 'cognitive',
            'diary', 'aux',
        )
        if channel in allocation
    }


def _trace_response_field(response, field):
    try:
        return getattr(response, field, None)
    except Exception:
        return None


def _build_generation_trace_payload(
    *, model, max_tokens, system_blocks, messages, attempt, attempts,
    trace_context, response=None, error=None, outcome='accepted',
    will_retry=False, retry_reason=None, parse_invalid_reason=None,
    acceptance_mode=None,
):
    """Build one bounded, content-free audit record for a Generator attempt."""
    trace_context = trace_context if isinstance(trace_context, dict) else {}
    message_rows = _trace_messages(messages)
    response_request_id = _trace_response_field(response, '_request_id')
    if response_request_id is None:
        response_request_id = _trace_response_field(response, 'request_id')
    response_model = _trace_response_field(response, 'model')
    normalized_outcome = _trace_enum(outcome, _TRACE_OUTCOMES)
    if normalized_outcome in (None, 'unknown'):
        normalized_outcome = 'provider_error'
    retrying = bool(will_retry)
    episodes = _trace_selected_episodes(trace_context.get('context_pack'))
    return {
        'endpoint': '/chat/text',
        'attempt': attempt,
        'max_attempts': attempts,
        'source_event_ref': _trace_ref(trace_context.get('source_event_id')),
        'assistant_turn_ref': _trace_ref(trace_context.get('assistant_turn_id')),
        'provider': _trace_enum(
            trace_context.get('provider'), _TRACE_PROVIDERS) or 'anthropic',
        'requested_model': _trace_token(model),
        'resolved_model': _trace_token(response_model),
        'response': {
            'model': _trace_token(response_model),
            'id': _trace_token(_trace_response_field(response, 'id')),
            'provider_request_id': _trace_token(response_request_id),
            'stop_reason': _trace_enum(
                _trace_response_field(response, 'stop_reason'), _TRACE_STOP_REASONS),
        },
        'outcome': normalized_outcome,
        'output_contract': (
            ('salvaged_plaintext' if acceptance_mode in ('plaintext', 'nonverbal')
             else 'structured_ok') if normalized_outcome == 'accepted'
            else 'retry_invalid' if normalized_outcome == 'parse_invalid' else None
        ),
        'acceptance_mode': (
            _trace_enum(acceptance_mode, {'structured', 'plaintext', 'nonverbal'})
            if normalized_outcome == 'accepted' else None
        ),
        'will_retry': retrying,
        # The reason is recorded even on the attempt that will not retry: that
        # is the attempt the user sees fail, so dropping it left the only
        # user-visible failure with no diagnosis.
        'retry_reason': _trace_enum(retry_reason, _TRACE_RETRY_REASONS),
        'parse_invalid_reason': (
            _trace_enum(parse_invalid_reason, _TRACE_RETRY_REASONS)
            if normalized_outcome == 'parse_invalid' else None
        ),
        'error_type': (
            _trace_error_type(error)
            if normalized_outcome == 'provider_error' else None
        ),
        'provider_error': (
            provider_diagnostics(
                error, model=model, provider='anthropic',
                base_url=_provider_base_url())
            if normalized_outcome == 'provider_error' else None
        ),
        'max_tokens': max_tokens,
        'system_block_count': len(system_blocks or []),
        'system_blocks': _trace_system_blocks(system_blocks),
        'message_count': len(message_rows),
        'messages': message_rows,
        'current_user_is_last': bool(
            message_rows and message_rows[-1].get('role') == 'user'),
        'selected_episode_count': len(episodes),
        'selected_episodes': episodes[:20],
        'selected_episodes_truncated': max(0, len(episodes) - 20),
        'schedule_context': _trace_schedule_context(trace_context.get('context_pack')),
        'context_budget_allocation': _trace_context_allocation(
            trace_context.get('context_pack')),
    }


def _emit_generation_trace(**kwargs):
    """Best-effort INFO audit logging; diagnostics must never affect generation."""
    if not kwargs.get('trace_context'):
        return
    try:
        payload = _build_generation_trace_payload(**kwargs)
        print('[generation_trace] ' + json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')))
    except Exception:
        try:
            print('[generation_trace] event=emit_failed')
        except Exception:
            pass


def _emit_generation_result(trace_context, scope, status, provider_calls, semantic_retries):
    """One content-free result per non-streaming generation call."""
    trace_context = trace_context if isinstance(trace_context, dict) else {}
    if scope not in ('chat', 'delayed', 'story', 'proactive',
                     'voice', 'voice_story', 'voice_proactive'):
        scope = 'unknown'
    try:
        payload = {
            'scope': scope,
            'status': status,
            'source_event_ref': _trace_ref(trace_context.get('source_event_id')),
            'provider_calls': provider_calls,
            'provider_call_level': 'sdk_create',
            'semantic_retries': semantic_retries,
        }
        print('[generation_result] ' + json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')))
    except Exception:
        pass


def _emit_generation_turn_link(source_event_id, assistant_turn_id):
    """Link the pre-generation correlation id to the eventual assistant turn."""
    try:
        payload = {
            'endpoint': '/chat/text',
            'event': 'assistant_turn_link',
            'source_event_ref': _trace_ref(source_event_id),
            'assistant_turn_ref': _trace_ref(assistant_turn_id),
        }
        print('[generation_trace] ' + json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')))
    except Exception:
        pass


# 共享校验（utils）在本模块保留旧名，避免调用点大面积改名。
_has_visible_text = has_visible_text
_msg_has_json_debris = msg_has_json_debris
_valid_msg = valid_reply_msg
_commit_ready = commit_ready_msgs


def _append_visible_assistant_raw(user_id, character_id, content, event_id,
                                  metadata=None):
    """Canonical chat_log write for a user-visible assistant bubble. Retry-safe."""
    if not event_id:
        return
    try:
        import raw_events
        extra = dict(metadata or {})
        extra.setdefault('assistant_turn_id', event_id)
        extra.setdefault('segment_index', 0)
        raw_events.append_raw_event(
            user_id, character_id,
            event_id=event_id,
            role='assistant',
            content=content,
            metadata=extra,
        )
    except Exception:
        pass


def resolve_voice_proactive_event_id(data):
    """Stable identity for /chat/voice/proactive. Never uses wall-clock minutes."""
    payload = data or {}
    req = str(payload.get('client_request_id') or '').strip()[:120]
    if req:
        return req
    explicit = str(
        payload.get('event_id')
        or payload.get('assistant_event_id')
        or payload.get('source_event_id')
        or ''
    ).strip()[:120]
    if explicit:
        return explicit
    return f'voice_proactive:{uuid.uuid4()}'


def resolve_chat_proactive_event_id(data):
    """Stable identity for /chat/proactive. Never uses content digest + calendar day."""
    payload = data or {}
    req = str(payload.get('client_request_id') or '').strip()[:120]
    if req:
        return req
    occurrence = str(
        payload.get('occurrence_id')
        or payload.get('task_occurrence_id')
        or payload.get('schedule_occurrence_id')
        or ''
    ).strip()[:120]
    if occurrence:
        return occurrence
    explicit = str(
        payload.get('event_id')
        or payload.get('assistant_event_id')
        or payload.get('source_event_id')
        or ''
    ).strip()[:120]
    if explicit:
        return explicit
    task_id = str(payload.get('task_id') or '').strip()
    due = str(
        payload.get('due_date')
        or payload.get('due_date_str')
        or ''
    ).strip()
    mode = str(payload.get('mode') or '').strip()
    if task_id and due and mode:
        return f'proactive:chat:task:{task_id}:{due}:{mode}'[:120]
    return f'proactive:chat:{uuid.uuid4()}'


def _generation_failed_response(user_id: str, character_id: str, total_days=None,
                                attempts=2, error_out=None):
    """Expose temporary provider failures as 503 with a retry delay.

    Other generation failures retain the existing 502 response.
    """
    print(f'[{user_id}][{character_id}] generation_failed; '
          f'max_semantic_attempts={attempts}; commit skipped')
    body = {
        'error': 'generation_failed',
        'generation_failed': True,
        'messages': [],
    }
    if total_days is not None:
        body['total_days'] = total_days
    retry_after = (error_out or {}).get('provider_retry_delay_seconds')
    if not isinstance(retry_after, int) or isinstance(retry_after, bool) or retry_after <= 0:
        return JSONResponse(body, status_code=502)
    body['error'] = 'provider_unavailable'
    body['retry_after_seconds'] = retry_after
    return JSONResponse(body, status_code=503,
                        headers={'Retry-After': str(retry_after)})


def _parse_reply(raw: str):
    """把模型回复解析成 JSON。内部状态块会先被剥离。"""
    _, parsed, _ = ingest_model_output(raw)
    return parsed


def _parse_generation(raw: str):
    """只拆模型原文：visible / parsed / state。绝不写数据库。"""
    visible, parsed, state = ingest_model_output(raw or '')
    return parsed, visible, state


def _ingest(raw: str, user_id: str = None, character_id: str = None):
    """兼容旧调用名。parse-only，不再隐式保存 OFFLINE_CHARACTER_STATES。"""
    return _parse_generation(raw)


def _commit_offline_state(user_id, character_id, state):
    if not state:
        return
    try:
        from relationship_state import save_offline_character_state
        save_offline_character_state(user_id, character_id, state)
        print(f'[{user_id}][{character_id}] 已保存 OFFLINE_CHARACTER_STATES '
              f'keys={list(state.keys())}')
    except Exception as e:
        print(f'[{user_id}][{character_id}] 保存 OFFLINE_CHARACTER_STATES 失败: {e}')


def _protocol_rejection_reason(parsed, raw='', min_messages=1, acceptance_mode=None):
    return rejection_reason(parsed, raw, min_messages, acceptance_mode)


def _han_and_kana_counts(text):
    s = str(text or '')
    han = sum('\u3400' <= ch <= '\u9fff' for ch in s)
    kana = sum(
        '\u3041' <= ch <= '\u3096' or '\u30a1' <= ch <= '\u30fa'
        or '\uff66' <= ch <= '\uff9f' for ch in s)
    return han, kana


def _translate_plaintext_fallback(text):
    """Translate recovered Chinese prose into spoken Japanese. None on any failure."""
    def has_kana(value):
        return any(
            '\u3041' <= ch <= '\u3096' or '\u30a1' <= ch <= '\u30fa'
            or '\uff66' <= ch <= '\uff9f' for ch in value)

    def has_han(value):
        return any('\u3400' <= ch <= '\u9fff' for ch in value)

    def clean_output(raw_text):
        """Keep the first <jp> body, or drop only leading and trailing non-script lines."""
        match = re.search(r'<jp>(.*?)</jp>', raw_text, re.DOTALL)
        if match:
            return match.group(1).strip()
        lines = raw_text.splitlines()
        start, end = 0, len(lines)
        while start < end and not (has_kana(lines[start]) or has_han(lines[start])):
            start += 1
        while end > start and not (has_kana(lines[end - 1]) or has_han(lines[end - 1])):
            end -= 1
        return '\n'.join(lines[start:end]).strip()

    try:
        source = str(text or '').strip()
        if not source:
            return None
        from ai_client import create_chat
        translated, _usage = create_chat(
            model=MODEL_JP_AUX,
            messages=[{
                'role': 'user',
                'content': (
                    '把下面这段中文翻成自然的日语口语。'
                    '保持原语气和人称。不增不删内容。'
                    '只输出日语正文，不要 JSON、不要解释、不要引号。'
                    '把日语正文放在 <jp> 和 </jp> 之间，标签外不要写任何东西。\n\n'
                    + source
                ),
            }],
            system=None,
            max_tokens=800,
            max_retries=0,
        )
    except Exception:
        return None
    if not isinstance(translated, str):
        return None
    cleaned = clean_output(translated)
    if not cleaned or not has_japanese_kana(cleaned) or cleaned == source:
        return None
    if '<jp>' in cleaned or '</jp>' in cleaned:
        return None
    for line in cleaned.splitlines():
        latin = any('A' <= ch <= 'Z' or 'a' <= ch <= 'z' for ch in line)
        if latin and not has_kana(line) and not has_han(line):
            return None
    return cleaned


def _generate_or_none(
    model, max_tokens, system_blocks, messages, *,
    attempts, log_tag, cache_tag, min_messages=1, salvage=False, reject_fn=None,
    generation_trace=None, error_out=None, observe_fn=None,
):
    """Bound transport attempts per semantic candidate, with at most one repair."""
    semantic_attempts = min(attempts, 2)
    repair_reason = None
    provider_calls = [0]
    generation_calls = 0
    translated_fallback = False
    scope = ('delayed' if isinstance(log_tag, str) and log_tag.startswith('delayed:')
             else cache_tag.split(':', 1)[0] if isinstance(cache_tag, str)
             else 'unknown')
    for attempt in range(semantic_attempts):
        request_system_blocks = system_blocks
        if repair_reason:
            request_system_blocks = [*system_blocks, {
                'type': 'text',
                'text': (
                    f'上一候选未满足输出协议（{repair_reason}）。只返回合法 JSON；'
                    'messages 数组必填且至少一条；'
                    'schedule_action_intent 等附加字段不能代替 messages。'
                    'messages 数组每项必须有 jp（日语）和 zh（忠实中文翻译）。'
                    '不要解释、不要 Markdown、不要把同一语言复制到两栏。'
                ),
            }]
        generation_calls += 1
        counter_token = _provider_call_counter.set(provider_calls)
        try:
            import config
            token_budget = max_tokens + (
                THINK_TOKEN_HEADROOM if getattr(config, 'REPLY_THINK_ENABLED', False) else 0)
            raw, response = _create_json_resilient(
                model, token_budget, request_system_blocks, messages)
        except Exception as exc:
            if error_out is not None:
                error_out['provider_auth_failed'] = is_auth_error(exc)
                error_out['provider_retry_delay_seconds'] = retry_delay_seconds(exc)
            _emit_generation_trace(
                model=model, max_tokens=max_tokens, system_blocks=request_system_blocks,
                messages=messages, attempt=attempt + 1, attempts=semantic_attempts,
                trace_context=generation_trace, error=exc,
                outcome='provider_error', will_retry=False,
            )
            detail = provider_diagnostics(
                exc, model=model, provider='anthropic',
                base_url=_provider_base_url())
            print(f'[generation] provider error: {type(exc).__name__} '
                  f'status_code={detail["status"] or "-"} '
                  f'provider_error_code={detail["code"] or "-"} '
                  f'provider_error_message={detail["message"] or "-"} '
                  f'model={detail["model"] or "-"} '
                  f'base_url_host={detail["base_url_host"] or "-"} '
                  f'request_id={detail["request_id"] or "-"}')
            break
        finally:
            _provider_call_counter.reset(counter_token)
        log_cache_usage(cache_tag, response)
        print(f'[generation] attempt {attempt+1} chars={len(raw or "")}')
        try:
            parsed, visible, state = _parse_generation(raw)
        except Exception as exc:
            _emit_generation_trace(
                model=model, max_tokens=max_tokens, system_blocks=request_system_blocks,
                messages=messages, attempt=attempt + 1, attempts=semantic_attempts,
                trace_context=generation_trace, response=response,
                outcome='parse_invalid', parse_invalid_reason='malformed_json',
            )
            print(f'[generation] parse error: {type(exc).__name__}')
            break

        # A model-supplied private marker can never grant the degraded exception.
        if isinstance(parsed, dict):
            parsed.pop('_acceptance_mode', None)
        acceptance_mode = 'structured'
        unusable_stop = _trace_response_field(response, 'stop_reason') in (
            'max_tokens', 'length', 'tool_use', 'pause_turn', 'refusal', 'content_filter')
        if (salvage and not unusable_stop and parsed is None and state is None
                and min_messages == 1):
            recovered = degraded_reply(raw)
            if recovered and (recovered['_acceptance_mode'] == 'nonverbal'
                              or attempt + 1 >= semantic_attempts):
                parsed = recovered
                acceptance_mode = recovered['_acceptance_mode']
        reason = ('malformed_json' if unusable_stop else _protocol_rejection_reason(
            parsed, raw, min_messages, acceptance_mode))
        translated_fallback = False
        source_text = None
        if (reason == 'jp_not_japanese' and acceptance_mode == 'plaintext'
                and attempt + 1 >= semantic_attempts and isinstance(parsed, dict)):
            current_messages = parsed.get('messages')
            if (isinstance(current_messages, list) and len(current_messages) == 1
                    and isinstance(current_messages[0], dict)
                    and isinstance(current_messages[0].get('jp'), str)):
                source_text = current_messages[0]['jp']
        if source_text is not None:
            han, kana = _han_and_kana_counts(source_text)
            import config as _config
            if (getattr(_config, 'TRANSLATE_FALLBACK_ENABLED', False)
                    and han >= 2 and kana < han):
                provider_calls[0] += 1
                try:
                    translated = _translate_plaintext_fallback(source_text)
                except Exception:
                    translated = None
                translated_text = translated.strip() if isinstance(translated, str) else ''
                if (translated_text and has_japanese_kana(translated_text)
                        and translated_text != source_text.strip()):
                    parsed = {
                        'emotion': '平静',
                        'messages': [{
                            'jp': translated_text,
                            'zh': source_text.strip(),
                        }],
                    }
                    acceptance_mode = 'structured'
                    reason = _protocol_rejection_reason(
                        parsed, raw, min_messages, 'structured')
                    translated_fallback = not reason
        if reason:
            # Malformed JSON fails immediately. Message shape, language and story
            # length errors get at most one semantic regeneration.
            will_retry = (reason in (
                'missing_messages', 'jp_equals_zh_verbal', 'zh_contains_kana',
                'jp_not_japanese', 'invalid_message_field', 'plaintext_verbal',
                'time_word_contradiction', 'negation_polarity_mismatch',
                'number_value_mismatch') and attempt + 1 < semantic_attempts)
            _emit_generation_trace(
                model=model, max_tokens=max_tokens, system_blocks=request_system_blocks,
                messages=messages, attempt=attempt + 1, attempts=semantic_attempts,
                trace_context=generation_trace, response=response,
                outcome='parse_invalid', will_retry=will_retry,
                retry_reason=reason, parse_invalid_reason=reason,
            )
            if not will_retry:
                break
            repair_reason = reason
            continue
        if observe_fn:
            try:
                observe_fn(parsed)
            except Exception as exc:
                try:
                    print(f'[temporal_check] observer_error={type(exc).__name__}')
                except Exception:
                    pass
        try:
            reason = reject_fn(parsed) if reject_fn else None
        except Exception as exc:
            print(f'[generation] candidate guard error: {type(exc).__name__}')
            reason = 'candidate_rejected'
        if reason:
            trace_reason = _trace_enum(reason, _TRACE_RETRY_REASONS)
            if trace_reason in (None, 'unknown'):
                trace_reason = 'candidate_rejected'
            will_retry = attempt + 1 < semantic_attempts
            _emit_generation_trace(
                model=model, max_tokens=max_tokens, system_blocks=request_system_blocks,
                messages=messages, attempt=attempt + 1, attempts=semantic_attempts,
                trace_context=generation_trace, response=response,
                outcome='candidate_rejected', will_retry=will_retry,
                retry_reason=trace_reason,
            )
            if not will_retry:
                break
            repair_reason = trace_reason
            continue
        _emit_generation_trace(
            model=model, max_tokens=max_tokens, system_blocks=request_system_blocks,
            messages=messages, attempt=attempt + 1, attempts=semantic_attempts,
            trace_context=generation_trace, response=response,
            outcome='accepted', will_retry=False, acceptance_mode=acceptance_mode,
        )
        status = ('translated_fallback' if translated_fallback
                  else 'degraded_plaintext' if acceptance_mode == 'plaintext'
                  else 'nonverbal_ok' if acceptance_mode == 'nonverbal'
                  else 'semantic_retry' if attempt else 'structured_ok')
        _emit_generation_result(
            generation_trace, scope, status, max(provider_calls[0], generation_calls),
            attempt)
        return parsed, state
    _emit_generation_result(
        generation_trace, scope, 'generation_failed',
        max(provider_calls[0], generation_calls), max(0, generation_calls - 1))
    return None, None


def _finalize_committed(result, min_messages=1):
    """finalize + 最终 commit gate。通过则 (emotion, msgs)，否则 (None, None)。"""
    if not result:
        return None, None
    emotion = result.get('emotion', '平静')
    if emotion not in EMOTIONS:
        emotion = '平静'
    msgs = finalize_user_messages(
        result.get('messages', []),
        preserve_text=result.get('_acceptance_mode') in ('plaintext', 'nonverbal'))
    if _protocol_rejection_reason(
            {'messages': msgs}, min_messages=min_messages,
            acceptance_mode=result.get('_acceptance_mode')):
        return None, None
    return emotion, msgs


def _safe_reply_to(data):
    reply_to = data.get('reply_to') or data.get('replyTo')
    if not isinstance(reply_to, dict):
        return None
    text = sanitize_user_reply(str(reply_to.get('text') or ''))[:500]
    if not text:
        return None
    return {
        'id': str(reply_to.get('id') or '')[:120],
        'name': str(reply_to.get('name') or '')[:60],
        'text': text,
        'role': str(reply_to.get('role') or '')[:20],
    }


def _busy_response(availability):
    """One response shape for non-text inbound routes blocked by a phase."""
    act = availability.get('activity') or {}
    return JSONResponse({
        'busy': True,
        'seen': bool(availability.get('seen')),
        'can_reply': False,
        'reply_state': availability.get('reply_state'),
        'activity': act.get('title', ''),
        'location': act.get('location', ''),
        'until': act.get('end_time', ''),
        'free_at': availability.get('free_at'),
        'phone_check_id': availability.get('opportunity_id'),
        'pending_phone_check_count': availability.get('pending_count') or 0,
    })


def _gate_voice_inbound(user_id, character_id, user_text, source_event_id, *, now=None):
    """Use the exact same canonical availability/phone-check path as text."""
    try:
        from reply_availability import check_reply_availability
        availability = check_reply_availability(
            character_id, user_id,
            source_event_id=source_event_id or '',
            pending_text=user_text,
            now=now,
            event_meta={
                'kind': 'voice',
                'source_event_id': source_event_id or '',
            },
        )
        if not availability.get('can_reply'):
            return availability, _busy_response(availability)
        return availability, None
    except Exception as exc:
        # Matching the text route's availability-error behavior preserves chat
        # availability if an operational database outage occurs.
        print(f'[{user_id}] voice schedule check skipped:{exc}')
        return None, None


_PREFLIGHT_FEEDBACK = {
    'fixed_future_event_conflict': (
        '上一候选的 schedule_action_intent 无法提交：插入点或延长点之后还有 '
        'fixedness=fixed 的安排，整段往后挪会被拒绝，把陪伴时段写短也过不了。'
        '请改用 cancel 取消挡路且不是 fixed 的安排，或把陪伴安排放到那条排死的安排'
        '结束之后再 insert，或在台词里直接说这个挪不了，并且不要输出该字段。'
    ),
    'fixed_event_requires_external_override': (
        '上一候选要取消的安排是 fixedness=fixed，提交会被拒绝。'
        '请在台词里说清楚动不了，不要假装答应，也不要输出 schedule_action_intent。'
    ),
    'insert_start_not_future': (
        '上一候选的 insert start_time 不是今天晚于现在的时间，提交会被拒绝。'
        '请改成更晚的今天时刻，或在台词里说明做不到，不要把没提交的改动说成事实。'
    ),
    'insert_overlaps_active_event': (
        '上一候选的 insert 与当前正在进行的安排重叠，提交会被拒绝。'
        '请先用 complete / cancel / extend 处理当前安排，或把陪伴时段改到它结束之后。'
    ),
    'active_event_requires_explicit_transition': (
        '上一候选的 insert 没有写 start_time，而现在有正在进行的安排，提交会被拒绝。'
        '请给陪伴安排一个晚于现在的 start_time，或先处理当前安排。'
    ),
}


def _preflight_schedule_rejection(character_id, user_id, parsed, *, now=None):
    raw = ((parsed or {}).get('schedule_action_intent')
           if isinstance(parsed, dict) else None)
    if not raw:
        return None
    try:
        from db_schedule import preflight_schedule_transition
        preview = preflight_schedule_transition(
            character_id, user_id, raw, now=now)
    except Exception as exc:
        print(f'[schedule] preflight skipped: {type(exc).__name__}')
        return None
    if not isinstance(preview, dict) or preview.get('ok', True):
        return None
    reason = preview.get('reason')
    if reason not in _PREFLIGHT_FEEDBACK:
        return None
    return reason


def _reject_schedule_candidate(character_id, user_id, parsed, system_blocks, *, now=None):
    from schedule_transition import validate_generated_schedule_reply
    reason, _world = validate_generated_schedule_reply(character_id, user_id, parsed, now=now)
    if reason:
        system_blocks.append({
            'type': 'text',
            'text': (
                '上一候选把 active 日程说成已经结束，但没有匹配 event_id/revision 的'
                '结构化 schedule_action_intent。文字不能修改现实；请按 canonical world '
                'state 重新生成。'
            ),
        })
        return reason
    reason = _preflight_schedule_rejection(
        character_id, user_id, parsed, now=now)
    if not reason:
        return None
    system_blocks.append({'type': 'text', 'text': _PREFLIGHT_FEEDBACK[reason]})
    return reason


def _commit_schedule_candidate(character_id, user_id, result, source_event_id=''):
    from schedule_transition import commit_generated_schedule_intent
    return commit_generated_schedule_intent(
        character_id, user_id, result, source_event_id=source_event_id)


def _user_prompt_with_reply(user_text, reply_to):
    if not reply_to:
        return user_text
    speaker = reply_to.get('name') or '上一条消息'
    return (
        f'【引用回复】她这次是在回复 {speaker} 的这条消息：'
        f'「{reply_to["text"]}」\n'
        f'【她的新消息】{user_text}'
    )


def _prompt_messages(user_id, character_id, short_memories, limit=24):
    """Recent context for the model. Deleted Raw Events are excluded."""
    _pack, messages = _turn_context(
        user_id, character_id, profile='default', limit=limit)
    return messages


def _turn_context(user_id, character_id, user_message='', profile='default',
                  limit=24, current_event_id=None, temporal_snapshot=None,
                  auto_pin_enabled=True, expand_recall_query=True):
    """Hot-context first; fail-closed on source validity; bounded fallback."""
    if temporal_snapshot is None:
        temporal_snapshot = get_temporal_snapshot(user_id, character_id)
    pack = None
    try:
        from context_layer import build_chat_context
        pack = build_chat_context(
            user_id, character_id,
            user_message=user_message or '',
            profile=profile,
            include_recall=True,
            current_event_id=current_event_id,
            temporal_snapshot=temporal_snapshot,
            now=temporal_snapshot.get('now_utc'),
            auto_pin_enabled=auto_pin_enabled,
            expand_recall_query=expand_recall_query,
        )
        if getattr(pack, 'failed_closed', False):
            return pack, []
        if pack and pack.messages:
            return pack, list(pack.messages)
    except Exception as e:
        try:
            from raw_events import SourceValidityError
            if isinstance(e, SourceValidityError):
                print(
                    f'[{user_id}][{character_id}] prompt history skipped: '
                    f'source validity unknown:{e}')
                return pack, []
        except Exception:
            pass
        print(f'[{user_id}][{character_id}] context_layer history skipped:{e}')
    try:
        from user_memory import get_short_memory_for_prompt
        from raw_events import SourceValidityError
        from context_layer import assemble_fallback_from_messages
        short_rows = list(get_short_memory_for_prompt(
            user_id, n=limit, character_id=character_id,
            exclude_event_ids=_context_event_ids(current_event_id),
            exclude_messages=[('user', user_message)] if current_event_id else None,
            now=temporal_snapshot.get('now_utc'), return_events=True,
            user_message=user_message or '') or [])
        fallback_pack = assemble_fallback_from_messages(
            short_rows, user_id=user_id, character_id=character_id, profile=profile,
            temporal_snapshot=temporal_snapshot)
        if pack is not None:
            for name in ('messages', 'raw_messages', 'history_time_facts',
                         'recent_event_ids', 'temporal_snapshot'):
                setattr(pack, name, getattr(fallback_pack, name))
            pack.items = [item for item in getattr(pack, 'items', [])
                          if item.item_type != 'hot_raw'] + list(fallback_pack.items)
            pack.allocation = dict(getattr(pack, 'allocation', {}) or {})
            pack.allocation['hot'] = fallback_pack.allocation.get('hot', 0)
            return pack, list(pack.messages)
        return fallback_pack, list(fallback_pack.messages)
    except Exception as e:
        try:
            from raw_events import SourceValidityError
            if isinstance(e, SourceValidityError):
                print(
                    f'[{user_id}][{character_id}] prompt history skipped: '
                    f'source validity unknown:{e}')
                return pack, []
        except Exception:
            pass
        print(f'[{user_id}][{character_id}] short_memory prompt skipped:{e}')
        return pack, []


def _context_event_ids(current_event_id):
    if current_event_id is None:
        return []
    values = [current_event_id] if isinstance(current_event_id, (str, int)) else current_event_id
    return [str(value).strip() for value in values if str(value).strip()]


def _raw_context_messages(pack):
    """Prompt time labels must not become recall keywords or cognitive input."""
    if pack is None:
        return []
    return list(getattr(pack, 'raw_messages', getattr(pack, 'messages', [])) or [])


def _prompt_local_time(value, snapshot):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    import config
    local_now = snapshot.get('now_local')
    zone = getattr(local_now, 'tzinfo', None) or getattr(config, 'CN_TZ', None) or timezone.utc
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(zone)


def _current_time_facts(snapshot, pack):
    import context_layer
    import temporal_awareness
    now = _prompt_local_time(snapshot.get('now_utc') or snapshot.get('now_local'), snapshot)
    history = getattr(pack, 'history_time_facts', {}) or {}
    previous = {role: _prompt_local_time(history.get(f'previous_{role}'), snapshot)
                for role in ('user', 'assistant')}
    last = _prompt_local_time(history.get('last_history_at'), snapshot)
    elapsed = {role: (int((now - value).total_seconds()) if now and value and value <= now else None)
               for role, value in previous.items()}
    phase_fn = getattr(temporal_awareness, 'clock_phase', None)
    state_fn = getattr(temporal_awareness, 'conversational_applicability', None)
    state = (state_fn(previous['assistant'], snapshot)['applicability'] if state_fn
             else (snapshot.get('conversational_state') or {}).get('applicability', 'unknown'))
    formatter = getattr(context_layer, 'format_prompt_elapsed', lambda seconds: f'{seconds}秒')
    lines = ['【后端当前时间事实】',
             f'now={now.isoformat() if now else "未知"}',
             f'timezone={now.tzinfo if now else "未知"}（现有配置）',
             f'clock_phase={phase_fn(now) if phase_fn and now else "unknown"}']
    for role, value in previous.items():
        seconds = elapsed[role]
        lines.extend((f'previous_{role}={value.isoformat() if value else "发送时间未知"}',
                      f'elapsed_since_previous_{role}='
                      + (f'{seconds}秒（{formatter(seconds)}）' if seconds is not None else '未知')))
    relation = ('same_calendar_day' if last.date() == now.date() else 'cross_calendar_day') if last and now else 'unknown'
    if last and now and last <= now:
        gap = int((now - last).total_seconds())
        cross_day = last.date() != now.date()
        if gap >= 25 * 60 or cross_day:
            lines.append(f'【对话间隔；距上一条={formatter(gap)}；跨日={"是" if cross_day else "否"}】')
    lines.extend((f'calendar_relation={relation}', f'retained_history_state={state}',
                  '这里只证明时间经过，不证明用户睡过、没睡或今晚刚到家。'))
    return '\n'.join(lines)


def _history_plus_current(messages, content, *, temporal_snapshot=None, context_pack=None):
    from context_layer import append_current_user_turn
    if temporal_snapshot is not None and messages and messages[-1].get('role') == 'user':
        blocks = messages[-1].get('content')
        if (isinstance(blocks, list) and len(blocks) == 2
                and blocks[0].get('text', '').startswith('【后端当前时间事实】')
                and blocks[1].get('text') == content):
            return [dict(message) for message in messages]
    out = append_current_user_turn(messages, content)
    if temporal_snapshot is not None and out and content:
        out[-1] = {'role': 'user', 'content': [
            {'type': 'text', 'text': _current_time_facts(temporal_snapshot, context_pack)},
            {'type': 'text', 'text': content},
        ]}
    return out


def _find_reply_clock_phase_conflict(text, snapshot):
    """Observe explicit present-time assertions; suggestions carry no time claim."""
    import temporal_awareness
    phase_fn = getattr(temporal_awareness, 'clock_phase', None)
    now = _prompt_local_time(snapshot.get('now_utc') or snapshot.get('now_local'), snapshot)
    if not now or not phase_fn:
        return None
    phase = phase_fn(now).split('(', 1)[0]
    labels = {
        '凌晨': {'early_morning'}, '深夜': {'early_morning', 'late_night'},
        '夜中': {'early_morning', 'late_night'}, '早上': {'morning', 'late_morning'},
        '朝': {'morning', 'late_morning'}, '上午': {'morning', 'late_morning'},
        '中午': {'noon'},
        '昼': {'noon', 'afternoon'}, '下午': {'afternoon'},
        '午後': {'noon', 'afternoon'}, '晚上': {'evening', 'late_night'},
    }
    for sentence in re.split(r'[。！？!?\n]', text or ''):
        if re.search(r'[「」『』“”"]|昨天|昨日|昨夜|刚才|剛才|之前|当时|那时|もし|なら|假如|如果|不是|ではな|じゃな|明天|明日|到时候', sentence):
            continue
        if (re.search(r'这么晚了|こんな遅い時間', sentence)
                and phase not in ('early_morning', 'evening', 'late_night')):
            return 'current_clock_phase_conflict'
        match = re.search(r'(?:现在|此刻|已经|今は|もう)(?:已经|是|、|，|\s)*('
                          + '|'.join(labels) + r')(?:了|だ|です|にな|$|[，,])', sentence)
        if match and phase not in labels[match.group(1)]:
            return 'current_clock_phase_conflict'
    return None


def _parse_anchor_number(text):
    if text.isdecimal():
        return int(text)
    digits = {'零': 0, '〇': 0, **dict(zip('一二三四五六七八九', range(1, 10)))}
    if all(char in digits for char in text):
        return int(''.join(str(digits[char]) for char in text))
    total = digit = 0
    for char in text:
        if char in digits:
            digit = digits[char]
        elif char in '十百千':
            total += (digit or 1) * {'十': 10, '百': 100, '千': 1000}[char]
            digit = 0
        else:
            return None
    return total + digit


def _numeric_anchors(text):
    """Finite explicit anchors; an unqualified twelve-hour clock stays ambiguous."""
    text = unicodedata.normalize('NFKC', text or '')
    number = r'[0-9零〇一二三四五六七八九十百千]+'
    anchors = []
    date = re.compile(r'(?<!\d)([0-9]{4})[-/]([0-9]{1,2})[-/]([0-9]{1,2})(?!\d)'
                      r'|(' + number + r')年(' + number + r')月(' + number + r')日')
    date_spans = []
    for match in date.finditer(text):
        parts = match.groups()[:3] if match.group(1) else match.groups()[3:]
        value = tuple(_parse_anchor_number(part) for part in parts)
        try:
            datetime(*value)
        except (TypeError, ValueError):
            return None
        anchors.append(('date', *value))
        date_spans.append(match.span())
    for start, end in reversed(date_spans):
        text = text[:start] + ' ' * (end - start) + text[end:]
    clock = re.compile(r'(?<![0-9])(?P<period>午前|午後|上午|下午|早上|晚上)?'
                       r'(?P<hour>' + number + r')(?:時(?!間)|时(?!间)|点|:)(?P<minute>'
                       + number + r')?(?P<half>半)?(?:分)?')
    spans = []
    for match in clock.finditer(text):
        hour = _parse_anchor_number(match.group('hour'))
        minute = 30 if match.group('half') else _parse_anchor_number(match.group('minute') or '0')
        if hour is None or minute is None or hour > 23 or minute > 59:
            return None
        period = match.group('period')
        explicit = bool(period or ':' in match.group(0) or hour > 12)
        if period:
            if not 1 <= hour <= 12:
                return None
            hour %= 12
            if period in ('午後', '下午', '晚上'):
                hour += 12
        anchors.append(('clock' if explicit else 'ambiguous_clock', hour, minute))
        spans.append(match.span())
    remaining = list(text)
    for start, end in spans:
        remaining[start:end] = ' ' * (end - start)
    for match in re.finditer(r'(' + number + r')(日元|日圆|分钟|分鐘|分間|分|時間|小时|小時|天|日|年|月|円|元|个|個)', ''.join(remaining)):
        unit = {'日元': 'currency', '日圆': 'currency',
                '分钟': 'minutes', '分鐘': 'minutes', '分間': 'minutes', '分': 'minutes',
                '時間': 'hours', '小时': 'hours', '小時': 'hours',
                '天': 'days', '日': 'days', '円': 'currency', '元': 'currency',
                '个': 'count', '個': 'count'}.get(match.group(2), match.group(2))
        anchors.append((unit, _parse_anchor_number(match.group(1))))
    return sorted(anchors)


def _find_bilingual_numeric_conflict(parsed):
    for message in (parsed or {}).get('messages') or []:
        jp, zh = message.get('jp'), message.get('zh')
        if not jp or not zh:
            continue
        left, right = _numeric_anchors(jp), _numeric_anchors(zh)
        if left is None or right is None or not left or not right:
            continue
        if any(anchor[0] == 'ambiguous_clock' for anchor in left + right):
            # Compare only twelve-hour values when either side omits AM/PM.
            def without_period(anchors):
                return sorted(('clock', anchor[1] % 12, anchor[2])
                              if anchor[0] in ('clock', 'ambiguous_clock') else anchor
                              for anchor in anchors)
            left, right = without_period(left), without_period(right)
        if left != right:
            return 'bilingual_numeric_anchor_mismatch'
    return None


def _observe_temporal_candidate(parsed, snapshot, context_pack, event_id):
    text = ' '.join(f'{message.get("jp", "")} {message.get("zh", "")}'
                    for message in (parsed or {}).get('messages') or [])
    prefix = re.sub(r'\s+', ' ', text).strip()
    checks = [('clock_phase', _find_reply_clock_phase_conflict(text, snapshot), prefix)]
    for message in (parsed or {}).get('messages') or []:
        for language in ('jp', 'zh'):
            candidate = (message.get(language) or '').lstrip()
            if candidate.startswith(('【历史消息', '【对话间隔', '【后端当前时间事实')):
                checks.append(('prompt_marker_echo', 'temporal_prompt_marker_echo', candidate))
    history = getattr(context_pack, 'history_time_facts', {}) or {}
    now = _prompt_local_time(snapshot.get('now_utc') or snapshot.get('now_local'), snapshot)
    intervals = {}
    for role in ('user', 'assistant'):
        previous = _prompt_local_time(history.get(f'previous_{role}'), snapshot)
        intervals[f'elapsed_since_previous_{role}'] = (
            int((now - previous).total_seconds()) if now and previous and previous <= now else None)
    for check_type, code, candidate in checks:
        if code:
            print('[temporal_check] ' + json.dumps({
                'check_type': check_type, 'error_code': code, 'event_id': event_id,
                'now': now.isoformat() if now else None, 'intervals': intervals,
                'candidate_prefix': candidate[:40],
            }, ensure_ascii=False, separators=(',', ':')))


def _reject_temporal_candidate(parsed, snapshot):
    """Keep time/marker guards hard; translation anchors follow shared policy."""
    from config import TRANSLATION_CHECKS_BLOCKING
    from utils import log_translation_check
    text = ' '.join(f'{message.get("jp", "")} {message.get("zh", "")}'
                    for message in (parsed or {}).get('messages') or [])
    clock_conflict = _find_reply_clock_phase_conflict(text, snapshot)
    if clock_conflict:
        return clock_conflict
    for index, message in enumerate((parsed or {}).get('messages') or [], 1):
        numeric_conflict = _find_bilingual_numeric_conflict({'messages': [message]})
        if numeric_conflict:
            log_translation_check(numeric_conflict, index,
                                  message.get('jp') or '', message.get('zh') or '')
            if TRANSLATION_CHECKS_BLOCKING:
                return numeric_conflict
    for message in (parsed or {}).get('messages') or []:
        for language in ('jp', 'zh'):
            candidate = (message.get(language) or '').lstrip()
            if candidate.startswith(('【历史消息', '【对话间隔', '【后端当前时间事实')):
                return 'temporal_prompt_marker_echo'
    return None


# ★ 记账透传辅助：只做基本形状校验,不写库(由前端确认后 POST /accounting/records)
def _extract_pending_tx(result: dict, user_id: str, tag: str = 'chat'):
    """从模型回复里抠出 pending_transaction 字段,校验后返回给前端。
    校验失败或字段不存在都返回 None,不抛错(记账不应影响主对话)。"""
    pt = result.get('pending_transaction') if isinstance(result, dict) else None
    if not pt:
        return None
    try:
        amt = float(pt.get('amount', 0))
        typ = pt.get('type')
        desc = (pt.get('desc') or '').strip()
        if amt > 0 and typ in ('in', 'out') and desc:
            out = {
                'type': typ,
                'category': pt.get('category', '其他'),
                'amount': amt,
                'desc': desc,
                'account_hint': pt.get('account_hint', ''),
                'date': pt.get('date'),
                'time': pt.get('time'),
            }
            print(f'[{user_id}] 💰 [{tag}] 检测到待确认记账 {typ} ¥{amt} {desc}')
            return out
    except Exception as e:
        print(f'[{user_id}] [{tag}] pending_transaction 解析失败:{e}')
    return None


# ═══════════════════════════════════════════════════════════════════
# ★ v4 感情判断异步触发器 —— 顶层函数，方便所有 endpoint 调用
# ═══════════════════════════════════════════════════════════════════
def _fire_relationship_update(user_id, character_id, user_text, full_jp,
                              core_snippet, recent_ctx, temporal_snapshot,
                              source_event_id=None):
    """子线程：调 process_turn 更新 v4 关系账本。
    ★ 用 sys.stderr 直写 + flush，避免 uvicorn stdout buffering 吞掉子线程输出。
    ★ 所有异常必须自己捕获——子线程报错默认无声。
    """
    import sys
    def _log(msg):
        # stderr 是 line-buffered，Zeabur/Docker 一定能捕获到
        sys.stderr.write(msg + '\n')
        sys.stderr.flush()

    try:
        from relationship_engine import process_turn
        _log(f'[rel_update] start {user_id}/{character_id} source={source_event_id or "-"}')
        result = process_turn(
            user_id=user_id,
            character_id=character_id,
            user_message=user_text,
            character_reply=full_jp,
            character_core_snippet=core_snippet,
            recent_context=recent_ctx,
            temporal_context=temporal_snapshot,
            source_event_id=source_event_id,
        )
        # 精简输出：只打关键数字 + action 列表 + error（不再刷 state summary 满屏）
        sig_n = result.get('signals_extracted', 0)
        app_n = result.get('signals_applied', 0)
        err = result.get('observer_error')
        err_code = str(err).split(':', 1)[0] if err else None
        actions = [a.get('result', {}).get('action', '?')
                   for a in result.get('applied', [])
                   if a.get('result')]
        _log(f'[rel_update] done {user_id}/{character_id} '
             f'signals={sig_n} applied={app_n} '
             f'actions={actions} err={err_code}')
        return result
    except Exception as e:
        _log(f'[rel_update] EXCEPTION {user_id}/{character_id}: '
             f'{type(e).__name__}')
        return {
            'signals_extracted': 0,
            'signals_applied': 0,
            'observer_error': f'process_turn_exception:{type(e).__name__}',
            'applied': [],
        }


def _start_relationship_update(user_id, character_id, user_text, full_jp,
                               char, short_memories, temporal_snapshot=None,
                               source_event_id=None, pack=None):
    """快捷方法：从 handler 里一行调用起 v4 更新线程。
    上下文优先来自 canonical pack，short_memory 只是兼容缓存。"""
    core_snippet = (char.get('core_prompt') or '')[:300]
    raw_messages = _raw_context_messages(pack)
    if raw_messages:
        recent_ctx = [
            {'role': m.get('role'), 'content': m.get('content')}
            for m in raw_messages[-6:]
        ]
    else:
        recent_ctx = [{'role': r, 'content': c} for r, c in (short_memories or [])[-6:]]
    return _fire_relationship_update(
        user_id, character_id, user_text, full_jp,
        core_snippet, recent_ctx, temporal_snapshot, source_event_id,
    )


def _text_effect_ctx(user_id, character_id, source_event_id, payload, extra=None):
    extra = dict(extra or {})
    char = extra.get('char') or get_character(character_id) or {}
    user_text = extra.get('user_text') or (payload or {}).get('_user_text') or ''
    full_jp = extra.get('full_jp') or ' '.join(
        str((m or {}).get('jp') or '') for m in (payload or {}).get('messages') or [])
    short_memories = extra.get('short_memories')
    if short_memories is None:
        short_memories = get_short_memory(user_id, SHORT_MEMORY_MAX, character_id)
    temporal_snapshot = extra.get('temporal_snapshot')
    if temporal_snapshot is None:
        temporal_snapshot = get_temporal_snapshot(user_id, character_id)
    ctx = {
        'user_text': user_text,
        'full_jp': full_jp,
        'msgs': extra.get('msgs') or (payload or {}).get('messages') or [],
        'char': char,
        'pack': extra.get('pack'),
        'short_memories': short_memories,
        'temporal_snapshot': temporal_snapshot,
        'availability': extra.get('availability'),
        'payload': payload,
        'save_short_memory': save_short_memory,
        'record_turn': record_turn,
        'enqueue_private_extraction': enqueue_private_extraction,
        'relationship_fn': lambda: _start_relationship_update(
            user_id, character_id, user_text, full_jp, char, short_memories,
            temporal_snapshot, source_event_id, pack=extra.get('pack')),
    }
    ctx.update(extra)
    return ctx


def _gate_chat_generation(user_id, character_id, source_event_id, endpoint):
    from db_generation_receipt import (
        hydrate_completed_generation_response, in_progress_body, resolve_generation,
    )
    from generation_effects import (
        client_coupled_effects, client_effects_pending_response,
        pending_client_effects, repair_completed_generation,
    )
    gate = resolve_generation(user_id, character_id, source_event_id, endpoint)
    action = gate.get('action')
    if action == 'in_progress':
        return gate, JSONResponse(
            in_progress_body(gate.get('source_event_id')), status_code=202)
    if action == 'replay':
        payload = gate.get('response') or {}
        sid = gate.get('source_event_id')
        effect_ctx = _text_effect_ctx(user_id, character_id, sid, payload)
        repair_completed_generation(
            user_id, character_id, sid, endpoint, payload,
            extra_ctx=effect_ctx)
        pending = pending_client_effects(
            user_id, character_id, sid, endpoint,
            client_coupled_effects(endpoint, payload, effect_ctx))
        if pending:
            return gate, JSONResponse(
                client_effects_pending_response(sid, pending), status_code=202)
        body = hydrate_completed_generation_response(
            user_id, character_id, sid, endpoint, payload=payload)
        return gate, JSONResponse(body)
    return gate, None


def _stamp_text_reply(msgs, source_event_id):
    from db_generation_receipt import ENDPOINT_CHAT_TEXT
    from db_generation_receipt import assistant_turn_id_for, stamp_assistant_messages
    turn_id = assistant_turn_id_for(ENDPOINT_CHAT_TEXT, source_event_id)
    return turn_id, stamp_assistant_messages(msgs, turn_id)


def _sticker_windows():
    try:
        import config
        cooldown = int(getattr(config, 'STICKER_COOLDOWN_TURNS', 3) or 3)
        repeat = int(getattr(config, 'STICKER_REPEAT_WINDOW', 10) or 10)
    except Exception:
        cooldown, repeat = 3, 10
    if cooldown < 1:
        cooldown = 3
    if repeat < 1:
        repeat = 10
    return cooldown, repeat


def _sticker_history_rows(cooldown, repeat):
    """Rows to fetch, not turns. One reply is a few bubbles plus a sticker."""
    return min(120, max(cooldown, repeat) * 6)


def _sticker_allowed(user_id, character_id, sticker_id):
    """Deterministic cooldown. A read failure drops the sticker, not the reply.

    Drop, rather than allow, when history cannot be read. Otherwise one failed
    read would send a sticker on every following turn. The exception stops
    here and does not fail the text reply.
    """
    cooldown, repeat = _sticker_windows()
    try:
        import db_chatlog
        turns = db_chatlog.recent_assistant_sticker_turns(
            user_id, character_id, _sticker_history_rows(cooldown, repeat))
    except Exception as exc:
        print(f'[sticker] history read failed:{type(exc).__name__}')
        return False
    recent = list(turns or [])[:repeat]
    if any(recent[:cooldown]):
        print(f'[sticker] dropped id={sticker_id} reason=cooldown')
        return False
    if any(sticker_id in marks for marks in recent):
        print(f'[sticker] dropped id={sticker_id} reason=repeat')
        return False
    return True


def _resolve_sticker(user_id, character_id, sticker_id):
    """Sibling of messages. Failure returns None and never fails the text reply."""
    try:
        sticker_id = str(sticker_id or '').strip()
        if not sticker_id:
            return None
        import sticker_registry
        if not sticker_registry.is_enabled():
            return None
        item = sticker_registry.get(sticker_id)
        if not item:
            print(f'[sticker] unknown id={sticker_id}')
            return None
        if not sticker_registry.usable_by(sticker_id, 'character'):
            print(f'[sticker] dropped id={sticker_id} reason=not_for_character')
            return None
        if not _sticker_allowed(user_id, character_id, sticker_id):
            return None
        url = sticker_registry.signed_url(sticker_id)
        if not url:
            return None
        return {
            'id': item.get('id') or sticker_id,
            'url': url,
            'desc': item.get('desc') or '',
        }
    except Exception as exc:
        print(f'[sticker] resolve skipped:{type(exc).__name__}')
        return None


@router.get('/sticker/url')
async def sticker_url(id: str = ''):
    """Re-sign one shared sticker. History stores the id, not this URL."""
    try:
        import sticker_registry
        url = sticker_registry.signed_url(id) if str(id or '').strip() else None
        item = sticker_registry.get(id) if url else None
    except Exception as exc:
        print(f'[sticker] url endpoint skipped:{type(exc).__name__}')
        url, item = None, None
    if not url:
        return JSONResponse({'error': 'sticker_unavailable'}, status_code=404)
    return {'id': id, 'url': url, 'desc': (item or {}).get('desc') or ''}


def _sticker_list_response():
    """User picker. Disabled or any failure is an empty 200, not an error."""
    try:
        import sticker_registry
        if not sticker_registry.is_enabled():
            return JSONResponse([])
        rows = []
        for item in sticker_registry.list_for_user() or []:
            sticker_id = str((item or {}).get('id') or '').strip()
            if not sticker_id:
                continue
            url = sticker_registry.signed_url(sticker_id)
            if not url:
                continue
            rows.append({
                'id': sticker_id,
                'desc': item.get('desc') or '',
                'emotion': item.get('emotion') or '',
                'url': url,
            })
        return JSONResponse(rows)
    except Exception as exc:
        print(f'[sticker] list endpoint skipped:{type(exc).__name__}')
        return JSONResponse([])


@router.get('/sticker/list')
async def sticker_list():
    return _sticker_list_response()


def _user_sticker_event_meta(sticker):
    """Canonical metadata for a user sticker. None leaves the text path unchanged.

    The id is stored as submitted. Catalog membership is checked only when a
    sticker is later shown, so a delisted id does not make this row illegal.
    Signed URLs are omitted; they expire and must not be written.
    """
    if not isinstance(sticker, dict):
        return None
    sticker_id = str(sticker.get('id') or '').strip()
    if not sticker_id:
        return None
    desc = sticker.get('desc')
    return {
        'kind': 'sticker',
        'sticker_id': sticker_id,
        'sticker_desc': '' if desc is None else str(desc),
    }


@router.post('/chat/text')
def chat_text(data: dict):
    from latency_telemetry import LatencyTrace, bind_trace, reset_trace
    import time as _time
    _trace = LatencyTrace('chat:text')
    _tok = bind_trace(_trace)
    _tmark = _time.perf_counter()

    def _latency_emit():
        try:
            _trace.emit()
        finally:
            reset_trace(_tok)

    user_text    = data.get('text', '')
    user_id      = data.get('user_id', 'default')
    character_id = data.get('character_id', DEFAULT_CHARACTER_ID)
    from db_generation_receipt import assign_source_event_id
    source_event_id, _legacy = assign_source_event_id(data.get('source_event_id'))
    reply_to = _safe_reply_to(data)
    defer = data.get('defer') is True

    if not user_text:
        _latency_emit()
        return JSONResponse({'error': 'no input'}, status_code=400)

    char = get_character(character_id)
    if not char:
        _latency_emit()
        return JSONResponse({'error': f'character {character_id} not found'}, status_code=404)

    sticker_meta = _user_sticker_event_meta(data.get('sticker'))
    try:
        if sticker_meta is None:
            save_user_short_memory_once(
                user_id, user_text, character_id, source_event_id=source_event_id)
        else:
            save_user_short_memory_once(
                user_id, user_text, character_id,
                source_event_id=source_event_id, event_meta=sticker_meta)
    except Exception:
        _latency_emit()
        return JSONResponse(
            {'error': 'canonical_source_unavailable', 'retryable': True,
             'source_event_id': source_event_id}, status_code=503)

    temporal_snapshot = get_temporal_snapshot(user_id, character_id)

    # ★ 角色日程:free / soft_busy / hard_busy。
    #   inbound busy 只写入 char_phone_check inbox，本请求不生成。
    #   到点/活动结束由 delayed_reply worker 走正常 chat pipeline。
    availability = None
    try:
        from reply_availability import check_reply_availability
        availability_kwargs = dict(
            character_id=character_id,
            user_id=user_id,
            source_event_id=source_event_id or '',
            pending_text=user_text,
            now=temporal_snapshot.get('now_local'),
            event_meta={
                'kind': 'text',
                'reply_to': reply_to,
                'source_event_id': source_event_id,
            },
        )
        availability = check_reply_availability(**availability_kwargs)
        # defer 只表示「有空就先攒着」。他真在忙时必须走原来的忙碌收件箱，
        # 不能把 inbox_reason 标成 batching，否则补回会说成连发。
        if defer and availability.get('can_reply'):
            availability = check_reply_availability(**availability_kwargs, batching=True)
            _trace.mark('availability', (_time.perf_counter() - _tmark) * 1000.0)
            _latency_emit()
            return JSONResponse({
                'deferred': True,
                'source_event_id': source_event_id,
                'pending_count': availability.get('pending_count') or 0,
            }, status_code=202)
        if not availability.get('can_reply'):
            act = availability.get('activity') or {}
            if availability.get('seen'):
                record_user_message(
                    user_id, character_id, source='chat_text_seen_busy',
                    prior_snapshot=temporal_snapshot,
                )
            print(f'[{user_id}] {character_id} {availability.get("reply_state")} '
                  f'seen={availability.get("seen")} pending_phone_check_count='
                  f'{availability.get("pending_count")} '
                  f'phone_check_id={availability.get("opportunity_id")}')
            _trace.mark('availability', (_time.perf_counter() - _tmark) * 1000.0)
            _latency_emit()
            return JSONResponse({
                'busy': True,
                'seen': bool(availability.get('seen')),
                'can_reply': False,
                'reply_state': availability.get('reply_state'),
                'activity': act.get('title', ''),
                'location': act.get('location', ''),
                'until': act.get('end_time', ''),
                'free_at': availability.get('free_at'),
                'phone_check_id': availability.get('opportunity_id'),
                'pending_phone_check_count': availability.get('pending_count') or 0,
                'seen_at': (
                    availability.get('seen_at').isoformat()
                    if getattr(availability.get('seen_at'), 'isoformat', None)
                    else availability.get('seen_at')
                ),
                'next_phone_check_at': (
                    availability.get('next_phone_check_at').isoformat()
                    if getattr(availability.get('next_phone_check_at'), 'isoformat', None)
                    else availability.get('next_phone_check_at')
                ),
                'total_days': update_chat_days(user_id),
            })
    except Exception as _e:
        print(f'[{user_id}] 日程检查跳过(不影响聊天):{_e}')
    if defer:
        _latency_emit()
        return JSONResponse({
            'error': 'inbox_unavailable',
            'retryable': True,
            'source_event_id': source_event_id,
        }, status_code=503)
    if availability and availability.get('can_reply'):
        try:
            from db_read_receipt import mark_immediate_seen
            mark_immediate_seen(user_id, character_id, source_event_id)
        except Exception as exc:
            print(f'[read_receipt] immediate text failed source_event_id={source_event_id} '
                  f'error={type(exc).__name__}')
            _latency_emit()
            return JSONResponse(
                {'error': 'read_receipt_unavailable', 'retryable': True,
                 'source_event_id': source_event_id}, status_code=503)
    _trace.mark('availability', (_time.perf_counter() - _tmark) * 1000.0)
    _tmark = _time.perf_counter()

    from db_generation_receipt import ENDPOINT_CHAT_TEXT
    gate, gated = _gate_chat_generation(
        user_id, character_id, source_event_id, ENDPOINT_CHAT_TEXT)
    if gated is not None:
        _latency_emit()
        return gated
    claim_token = gate.get('claim_token')
    source_event_id = gate.get('source_event_id') or source_event_id

    total_days = update_chat_days(user_id)
    # Compatibility cache for relationship observer only — not the prompt fact source.
    short_memories = get_short_memory(user_id, SHORT_MEMORY_MAX, character_id)
    pack, messages = _turn_context(
        user_id, character_id, user_text, profile='text',
        current_event_id=source_event_id,
        temporal_snapshot=temporal_snapshot)
    messages = _history_plus_current(
        messages, _user_prompt_with_reply(user_text, reply_to),
        temporal_snapshot=temporal_snapshot, context_pack=pack)
    if 'hot' not in _trace.marks:
        _trace.mark('hot', (_time.perf_counter() - _tmark) * 1000.0)
    _tmark = _time.perf_counter()

    recall_query = user_text
    raw_messages = _raw_context_messages(pack)
    if raw_messages:
        tails = [
            m.get('content', '') for m in raw_messages[-2:]
            if isinstance(m.get('content'), str)
        ]
        if tails:
            recall_query = user_text + ' ' + ' '.join(tails)

    system_blocks = build_system_blocks(
        user_id, character_id, recall_query, temporal_snapshot=temporal_snapshot,
        context_pack=pack)
    _trace.mark('prompt', (_time.perf_counter() - _tmark) * 1000.0)
    _tmark = _time.perf_counter()

    def reject_calendar(parsed):
        reply_text = ' '.join(
            f'{m.get("jp", "")} {m.get("zh", "")}'
            for m in parsed['messages']
        )
        calendar_conflict = find_reply_calendar_conflict(
            user_text,
            reply_text,
            now_utc=temporal_snapshot.get('now_utc'),
        )
        if not calendar_conflict:
            return None
        system_blocks.append({
            'type': 'text',
            'text': (
                '上一候选回复违反了后端确定的日历事实，错误代码：'
                f'{calendar_conflict}。必须按“确定性日历锚点”重新生成；'
                '已经过去的今天中午不能当作未来，明天中午也不能改成今天中午。'
            ),
        })
        print(f'[{user_id}][{character_id}] 时间矛盾，拒绝候选并重试：'
              f'{calendar_conflict}')
        return calendar_conflict

    def reject_schedule(parsed):
        return _reject_schedule_candidate(
            character_id, user_id, parsed, system_blocks,
            now=temporal_snapshot.get('now_local'))

    def reject_reply(parsed):
        return (reject_calendar(parsed)
                or reject_schedule(parsed)
                or _reject_temporal_candidate(parsed, temporal_snapshot))

    generation_trace = {
        'source_event_id': source_event_id,
        'turn_correlation_id': source_event_id,
        'provider': 'anthropic',
        'context_pack': pack,
    }
    generation_error = {}

    from db_generation_receipt import GenerationHeartbeat
    with GenerationHeartbeat(
            user_id, character_id, source_event_id, ENDPOINT_CHAT_TEXT, claim_token):
        result, committed_state = _generate_or_none(
            MODEL_MAIN, 1500, system_blocks, messages,
            attempts=2,
            log_tag=f'{user_id}][{character_id}',
            cache_tag=f'chat:{character_id}',
            salvage=True,
            reject_fn=reject_reply,
            observe_fn=lambda parsed: _observe_temporal_candidate(
                parsed, temporal_snapshot, pack, source_event_id),
            generation_trace=generation_trace,
            error_out=generation_error,
        )
    llm_ms = (_time.perf_counter() - _tmark) * 1000.0
    _trace.mark('llm', llm_ms)
    _trace.mark('first_token', llm_ms)

    if not result:
        try:
            from db_generation_receipt import fail_generation
            fail_generation(
                user_id, character_id, source_event_id, ENDPOINT_CHAT_TEXT,
                claim_token, last_error='generation_failed')
        except Exception:
            pass
        _latency_emit()
        return _generation_failed_response(user_id, character_id, total_days,
                                           attempts=2, error_out=generation_error)

    emotion, msgs = _finalize_committed(result)
    if msgs is None:
        try:
            from db_generation_receipt import fail_generation
            fail_generation(
                user_id, character_id, source_event_id, ENDPOINT_CHAT_TEXT,
                claim_token, last_error='commit_not_ready')
        except Exception:
            pass
        _latency_emit()
        return _generation_failed_response(user_id, character_id, total_days, attempts=2)

    # Structured transition commit happens before the visible reply is stored
    # or returned.  If a concurrent revision makes it stale, fail closed rather
    # than showing text which would disagree with the canonical world.
    transition = _commit_schedule_candidate(
        character_id, user_id, result, source_event_id)
    if not transition.get('ok'):
        try:
            from db_generation_receipt import fail_generation
            fail_generation(
                user_id, character_id, source_event_id, ENDPOINT_CHAT_TEXT,
                claim_token, last_error=transition.get('reason') or 'schedule_transition_failed')
        except Exception:
            pass
        _latency_emit()
        return _generation_failed_response(user_id, character_id, total_days, attempts=2)

    _commit_offline_state(user_id, character_id, committed_state)

    turn_id, msgs = _stamp_text_reply(msgs, source_event_id)
    full_jp = ' '.join(m['jp'] for m in msgs)

    reminder_spec = None
    if result.get('reminder'):
        rem = result['reminder']
        reminder_spec = {
            'date': rem.get('date'),
            'time': rem.get('time'),
            'content': rem.get('content', ''),
            'notification': rem.get('notification', ''),
        }

    pending_tx = _extract_pending_tx(result, user_id, tag='chat')

    resp = {
        'emotion': emotion,
        'messages': msgs,
        'total_days': total_days,
        'assistant_turn_id': turn_id,
        'source_event_id': source_event_id,
        '_user_text': user_text,
    }
    if result.get('_acceptance_mode'):
        resp['_acceptance_mode'] = result['_acceptance_mode']
    if reminder_spec:
        resp['reminder'] = reminder_spec
    if result.get('cancel_reminder'):
        resp['_cancel_reminder'] = result.get('cancel_reminder')
    if pending_tx:
        resp['pending_transaction'] = pending_tx
    sticker = _resolve_sticker(user_id, character_id, result.get('sticker_id'))
    if sticker:
        resp['sticker'] = sticker
    if result.get('proactive_promise'):
        resp['_proactive_promise'] = result.get('proactive_promise')
    if not transition.get('noop'):
        resp['schedule_transition'] = transition

    # 重要反思只由 Slow Loop diary_entries 写入。这里不再做 per-turn diary judge。
    from generation_effects import (
        client_effects_pending_response, commit_and_run_effects,
        pending_client_effects,
    )
    from db_generation_receipt import hydrate_completed_generation_response
    effect_ctx = _text_effect_ctx(
        user_id, character_id, source_event_id, resp,
        extra={
            'user_text': user_text,
            'full_jp': full_jp,
            'msgs': msgs,
            'char': char,
            'pack': pack,
            'short_memories': short_memories,
            'temporal_snapshot': temporal_snapshot,
            'availability': availability,
        },
    )
    effect_state = commit_and_run_effects(
        user_id, character_id, source_event_id, ENDPOINT_CHAT_TEXT,
        claim_token, resp, ctx=effect_ctx)
    if effect_state.get('completed'):
        _emit_generation_turn_link(source_event_id, turn_id)
    pending = pending_client_effects(
        user_id, character_id, source_event_id, ENDPOINT_CHAT_TEXT,
        effect_state.get('client_effects'))
    if pending:
        _latency_emit()
        return JSONResponse(
            client_effects_pending_response(source_event_id, pending),
            status_code=202)

    live = hydrate_completed_generation_response(
        user_id, character_id, source_event_id, ENDPOINT_CHAT_TEXT, payload=resp)
    print(f'[TTS:{TTS_PROVIDER}] {character_id} emotion={emotion} segs={len(msgs)} days={total_days}')
    _latency_emit()
    return JSONResponse(live)


@router.post('/chat/flush')
def chat_flush(data: dict):
    """Claim the open batching inbox and return one normal chat reply.

    Does not go through the delayed-reply hourly quota. A missed flush is
    left for the worker, which arms the same row at next_phone_check_at.
    """
    user_id = data.get('user_id', 'default')
    character_id = data.get('character_id', DEFAULT_CHARACTER_ID)
    from delayed_reply import flush_batching_reply
    result = flush_batching_reply(user_id, character_id)
    if result.get('ok'):
        body = {
            'emotion': result.get('emotion'),
            'messages': result.get('messages') or [],
            'assistant_turn_id': result.get('turn_id'),
            'source_event_id': result.get('source_event_id'),
            'full_jp': result.get('full_jp') or '',
            'already_delivered': bool(result.get('already_delivered')),
        }
        if result.get('sticker'):
            body['sticker'] = result['sticker']
        return JSONResponse(body)
    reason = result.get('reason') or 'nothing_pending'
    if reason in ('nothing_pending', 'skip', 'defer', 'postpone'):
        return JSONResponse({
            'flushed': False,
            'reason': reason,
            'messages': [],
        })
    return _generation_failed_response(user_id, character_id, attempts=1)


# ─────────────────── 长故事模式（文本）───────────────────

STORY_SCENE = '''

【★ 故事模式——必须遵守】
对方想听你讲一个完整的故事。用你自己的视角和口吻来讲。
1. 故事要完整：有开头、发展、高潮、结尾，一口气讲完，不要中途停。
2. 融入你的性格。
3. 分成 10-15 个气泡，每个气泡是故事的一小段。
4. 每个气泡的【日语】控制在 40-120 字之间——这点很重要，单段太长会影响语音合成质量。
5. jp 必须是纯日语，zh 是对应的中文翻译，不要把中文混进 jp。

严格按这个 JSON 返回：
{"emotion":"情绪","messages":[{"jp":"第一段日语","zh":"第一段中文"},{"jp":"第二段日语","zh":"第二段中文"}]}'''


@router.post('/chat/story')
async def chat_story(data: dict):
    user_text    = data.get('text', '')
    user_id      = data.get('user_id', 'default')
    character_id = data.get('character_id', DEFAULT_CHARACTER_ID)

    if not user_text:
        return JSONResponse({'error': 'no input'}, status_code=400)

    char = get_character(character_id)
    if not char:
        return JSONResponse({'error': f'character {character_id} not found'}, status_code=404)

    temporal_snapshot = get_temporal_snapshot(user_id, character_id)
    total_days = update_chat_days(user_id)
    pack, messages = _turn_context(
        user_id, character_id, user_text, profile='story',
        current_event_id=str(data.get('source_event_id') or '').strip() or None,
        temporal_snapshot=temporal_snapshot)
    messages = _history_plus_current(
        messages, user_text, temporal_snapshot=temporal_snapshot, context_pack=pack)

    recall_query = user_text
    raw_messages = _raw_context_messages(pack)
    if raw_messages:
        tails = [
            m.get('content', '') for m in raw_messages[-2:]
            if isinstance(m.get('content'), str)
        ]
        if tails:
            recall_query = user_text + ' ' + ' '.join(tails)

    system_blocks = build_system_blocks(
        user_id, character_id, recall_query, extra_suffix=STORY_SCENE,
        temporal_snapshot=temporal_snapshot, context_pack=pack)

    source_event_id = str(data.get('source_event_id') or '').strip() or f'story:{uuid.uuid4()}'
    save_user_short_memory_once(
        user_id, user_text, character_id, source_event_id=source_event_id)

    result, committed_state = _generate_or_none(
        MODEL_MAIN, 4000, system_blocks, messages,
        attempts=2,
        log_tag=f'story:{character_id}',
        cache_tag=f'story:{character_id}',
    )
    emotion, msgs = _finalize_committed(result)
    if msgs is None:
        return _generation_failed_response(user_id, character_id, total_days, attempts=2)

    _commit_offline_state(user_id, character_id, committed_state)

    full_jp = ' '.join(m['jp'] for m in msgs)
    # Successful visible speech owns its source and durable utterance job.
    save_short_memory(
        user_id, 'assistant', full_jp, character_id,
        source_event_id=f'{source_event_id}:reply',
        metadata={'turn_aggregate': True, 'assistant_turn_id': f'{source_event_id}:reply'})
    record_turn(
        user_id, character_id, source='chat_story',
        prior_snapshot=temporal_snapshot,
    )

    voice_id = char.get('voice_id')
    for m in msgs:
        m['audio_b64'] = tts_to_b64(m['jp'], emotion, voice_id)

    total_chars = sum(len(m['jp']) for m in msgs)
    print(f'[story] {character_id} emotion={emotion} segs={len(msgs)} chars={total_chars} days={total_days}')

    return JSONResponse({
        'emotion': emotion,
        'messages': msgs,
        'total_days': total_days,
        'total_chars': total_chars,
    })


# ─────────────────── 主动消息（日程提醒 / 超时追问） ───────────────────

@router.post('/chat/proactive')
async def chat_proactive(data: dict):
    user_id      = data.get('user_id', 'default')
    task_title   = data.get('task_title', '')
    mode         = data.get('mode', 'remind')
    character_id = data.get('character_id', DEFAULT_CHARACTER_ID)

    if not task_title:
        return JSONResponse({'error': 'no task'}, status_code=400)

    char = get_character(character_id)
    if not char:
        return JSONResponse({'error': f'character {character_id} not found'}, status_code=404)

    temporal_snapshot = get_temporal_snapshot(user_id, character_id)
    if mode == 'remind':
        trigger = f'【系统触发：到提醒时间了】现在该主动提醒对方去做这件事："{task_title}"。语气慵懒又带点关心，1条气泡。'
    else:
        trigger = f'【系统触发：超时未完成】对方之前要做"{task_title}"，已经过了时间没动静。主动问她做完了没，带点调侃或假装不在意的关心，1条气泡。'

    short_memories = get_short_memory(user_id, 4, character_id)
    pack, messages = _turn_context(
        user_id, character_id, task_title, profile='proactive',
        temporal_snapshot=temporal_snapshot)
    if pack and getattr(pack, 'failed_closed', False):
        messages = []
    elif messages:
        messages = list(messages)
    else:
        messages = [{'role': r, 'content': c} for r, c in short_memories]
    messages = _history_plus_current(messages, trigger)

    system_blocks = build_system_blocks(
        user_id, character_id, task_title, temporal_snapshot=temporal_snapshot,
        context_pack=pack)

    result, committed_state = _generate_or_none(
        MODEL_MAIN, 400, system_blocks, messages,
        attempts=2,
        log_tag=f'proactive:{character_id}',
        cache_tag=f'proactive:{character_id}',
    )
    emotion, msgs = _finalize_committed(result)
    if msgs is None:
        print(f'[{user_id}][{character_id}] proactive generation_failed mode={mode} task={task_title}')
        return _generation_failed_response(user_id, character_id, attempts=2)

    _commit_offline_state(user_id, character_id, committed_state)

    full_jp = ' '.join(m['jp'] for m in msgs)
    event_id = resolve_chat_proactive_event_id(data)
    save_short_memory(
        user_id, 'assistant', full_jp, character_id,
        source_event_id=event_id,
    )
    _append_visible_assistant_raw(
        user_id, character_id, full_jp, event_id,
        metadata={'proactive_kind': f'chat_{mode}', 'task_title': task_title},
    )
    record_assistant_message(
        user_id, character_id, source=f'chat_proactive:{mode}',
        prior_snapshot=temporal_snapshot,
    )

    voice_id = char.get('voice_id')
    for m in msgs:
        m['audio_b64'] = tts_to_b64(m['jp'], emotion, voice_id)

    print(f'[proactive] {character_id} mode={mode} task={task_title}')
    return JSONResponse({
        'emotion': emotion,
        'messages': msgs,
        'assistant_turn_id': event_id,
        'event_id': event_id,
    })


# ─────────────────── 语音通话专用（Haiku 极速版） ───────────────────

VOICE_CALL_SCENE = '''

【★ 语音通话场景】
现在在和对方打电话。回复自然口语化，根据对方说的话灵活决定回复条数和长度：
- 简单寒暄/短句 → 1条气泡，简短回应
- 对方说了重要的事/问了复杂的问题 → 可以分2-3条气泡，像真打电话一样自然衔接
- 每条气泡10-50字，不要长篇大论，但也不要过于压缩。'''


@router.post('/chat/voice_text')
async def chat_voice_text(data: dict):
    """语音通话快速回复（Haiku，比 Sonnet 快 2-3 倍）"""
    user_text    = data.get('text', '')
    user_id      = data.get('user_id', 'default')
    character_id = data.get('character_id', DEFAULT_CHARACTER_ID)

    if not user_text:
        return JSONResponse({'error': 'no input'}, status_code=400)

    char = get_character(character_id)
    if not char:
        return JSONResponse({'error': f'character {character_id} not found'}, status_code=404)

    source_event_id = (str(data.get('source_event_id') or '').strip()
                       or f'voice_inbound:{uuid.uuid4()}')
    temporal_snapshot = get_temporal_snapshot(user_id, character_id)
    availability, busy = _gate_voice_inbound(
        user_id, character_id, user_text, source_event_id,
        now=temporal_snapshot.get('now_local'))
    if busy is not None:
        if availability and availability.get('seen'):
            save_user_short_memory_once(
                user_id, user_text, character_id, source_event_id=source_event_id)
        return busy
    pack, messages = _turn_context(
        user_id, character_id, user_text, profile='voice',
        current_event_id=source_event_id,
        temporal_snapshot=temporal_snapshot)
    messages = _history_plus_current(
        messages, user_text, temporal_snapshot=temporal_snapshot, context_pack=pack)

    system_blocks = build_system_blocks(
        user_id, character_id, user_text, extra_suffix=VOICE_CALL_SCENE,
        temporal_snapshot=temporal_snapshot, context_pack=pack)

    save_user_short_memory_once(
        user_id, user_text, character_id, source_event_id=source_event_id)
    if availability and availability.get('can_reply'):
        from db_read_receipt import mark_immediate_seen
        mark_immediate_seen(user_id, character_id, source_event_id)

    result, committed_state = _generate_or_none(
        MODEL_JP_AUX, 500, system_blocks, messages,
        attempts=2,
        log_tag=f'voice:{character_id}',
        cache_tag=f'voice:{character_id}',
        salvage=True,
        reject_fn=lambda parsed: _reject_schedule_candidate(
            character_id, user_id, parsed, system_blocks,
            now=temporal_snapshot.get('now_local')),
    )
    emotion, msgs = _finalize_committed(result)
    if msgs is None:
        return _generation_failed_response(user_id, character_id, attempts=2)

    transition = _commit_schedule_candidate(
        character_id, user_id, result, source_event_id)
    if not transition.get('ok'):
        return _generation_failed_response(user_id, character_id, attempts=2)

    _commit_offline_state(user_id, character_id, committed_state)

    full_jp = ' '.join(m['jp'] for m in msgs)
    # Successful visible speech owns its source and durable utterance job.
    save_short_memory(
        user_id, 'assistant', full_jp, character_id,
        source_event_id=f'{source_event_id}:reply',
        metadata={'turn_aggregate': True, 'assistant_turn_id': f'{source_event_id}:reply'})
    record_turn(
        user_id, character_id, source='chat_voice_text',
        prior_snapshot=temporal_snapshot,
    )

    voice_id = char.get('voice_id')
    for m in msgs:
        m['audio_b64'] = tts_to_b64(m['jp'], emotion, voice_id)

    print(f'[voice_text] {character_id} emotion={emotion} segs={len(msgs)}')
    body = {'emotion': emotion, 'messages': msgs}
    if not transition.get('noop'):
        body['schedule_transition'] = transition
    return JSONResponse(body)


# ─────────────────── 语音通话·长故事模式 ───────────────────

VOICE_STORY_SCENE = '''

【★ 语音通话·长故事模式】
对方想在通话里听你讲故事。用你自己的视角和口吻，像真的在电话里娓娓道来。
1. 故事要完整：开头、发展、高潮、结尾，一口气讲完。
2. 分成 8-15 个气泡，每个气泡是故事的一小段。
3. 每个气泡的【日语】控制在 40-90 字之间——通话场景要短一点更自然，也保证语音质量。
4. jp 必须是纯日语，zh 是对应中文翻译，不要把中文混进 jp。

严格按这个 JSON 返回：
{"emotion":"情绪","messages":[{"jp":"第一段日语","zh":"第一段中文"},{"jp":"第二段日语","zh":"第二段中文"}]}'''


@router.post('/chat/voice_story')
async def chat_voice_story(data: dict):
    user_text    = data.get('text', '')
    user_id      = data.get('user_id', 'default')
    character_id = data.get('character_id', DEFAULT_CHARACTER_ID)

    if not user_text:
        return JSONResponse({'error': 'no input'}, status_code=400)

    char = get_character(character_id)
    if not char:
        return JSONResponse({'error': f'character {character_id} not found'}, status_code=404)

    source_event_id = (str(data.get('source_event_id') or '').strip()
                       or f'voice_story:{uuid.uuid4()}')
    temporal_snapshot = get_temporal_snapshot(user_id, character_id)
    availability, busy = _gate_voice_inbound(
        user_id, character_id, user_text, source_event_id,
        now=temporal_snapshot.get('now_local'))
    if busy is not None:
        if availability and availability.get('seen'):
            save_user_short_memory_once(
                user_id, user_text, character_id, source_event_id=source_event_id)
        return busy
    pack, messages = _turn_context(
        user_id, character_id, user_text, profile='voice',
        current_event_id=source_event_id,
        temporal_snapshot=temporal_snapshot)
    messages = _history_plus_current(
        messages, user_text, temporal_snapshot=temporal_snapshot, context_pack=pack)

    system_blocks = build_system_blocks(
        user_id, character_id, user_text, extra_suffix=VOICE_STORY_SCENE,
        temporal_snapshot=temporal_snapshot, context_pack=pack)

    save_user_short_memory_once(
        user_id, user_text, character_id, source_event_id=source_event_id)
    if availability and availability.get('can_reply'):
        from db_read_receipt import mark_immediate_seen
        mark_immediate_seen(user_id, character_id, source_event_id)

    result, committed_state = _generate_or_none(
        MODEL_MAIN, 3000, system_blocks, messages,
        attempts=2,
        log_tag=f'voice_story:{character_id}',
        cache_tag=f'voice_story:{character_id}',
        min_messages=3,
        reject_fn=lambda parsed: _reject_schedule_candidate(
            character_id, user_id, parsed, system_blocks,
            now=temporal_snapshot.get('now_local')),
    )
    emotion, msgs = _finalize_committed(result, min_messages=3)
    if msgs is None:
        return _generation_failed_response(user_id, character_id, attempts=2)

    transition = _commit_schedule_candidate(
        character_id, user_id, result, source_event_id)
    if not transition.get('ok'):
        return _generation_failed_response(user_id, character_id, attempts=2)

    _commit_offline_state(user_id, character_id, committed_state)

    full_jp = ' '.join(m['jp'] for m in msgs)
    # Successful visible speech owns its source and durable utterance job.
    save_short_memory(
        user_id, 'assistant', full_jp, character_id,
        source_event_id=f'{source_event_id}:reply',
        metadata={'turn_aggregate': True, 'assistant_turn_id': f'{source_event_id}:reply'})
    record_turn(
        user_id, character_id, source='chat_voice_story',
        prior_snapshot=temporal_snapshot,
    )

    voice_id = char.get('voice_id')
    for m in msgs:
        m['audio_b64'] = tts_to_b64(m['jp'], emotion, voice_id)

    total_chars = sum(len(m['jp']) for m in msgs)
    print(f'[voice_story] {character_id} emotion={emotion} segs={len(msgs)} chars={total_chars}')

    body = {
        'emotion': emotion,
        'messages': msgs,
        'total_chars': total_chars,
    }
    if not transition.get('noop'):
        body['schedule_transition'] = transition
    return JSONResponse(body)


# ─────────────────── 语音通话主动开口（接通开场 / 沉默追问） ───────────────────

@router.post('/chat/voice/proactive')
async def chat_voice_proactive(data: dict):
    user_id         = data.get('user_id', 'default')
    character_id    = data.get('character_id', DEFAULT_CHARACTER_ID)
    mode            = data.get('mode', 'idle')
    silence_seconds = int(data.get('silence_seconds', 15))

    char = get_character(character_id)
    if not char:
        return JSONResponse({'error': f'character {character_id} not found'}, status_code=404)

    temporal_snapshot = get_temporal_snapshot(user_id, character_id)
    try:
        import db_schedule
        world = db_schedule.get_current_world_state(
            character_id, user_id, temporal_snapshot.get('now_local'))
        if not (world.get('availability') or {}).get('can_reply', True):
            return JSONResponse({
                'busy': True,
                'can_reply': False,
                'reply_state': world['availability'].get('reply_state'),
                'activity': (world.get('activity') or {}).get('title', ''),
            })
    except Exception as exc:
        print(f'[{user_id}] voice proactive schedule check skipped:{exc}')
    if mode == 'greeting':
        trigger = ('【系统:电话刚接通。'
                   '按你此刻对她的【真实态度】开口——不是"客服接通"式打招呼,不是默认关心。'
                   '如果记忆里你们【几乎不认识】(短记忆里没什么东西),你的反应应该像"陌生人突然打进来电话"——警觉/不解/追问"是谁""什么事",按你的人设自然反应。'
                   '如果之前刚吵过、刚被冒犯过、话题正憋着气,那就【带着那股气】开口,不要装没事。'
                   '如果之前聊得正常,就顺着上一句自然接下去(别复述)。'
                   '1-2 句,自然口语。'
                   '★ 严禁默认"想听你声音"/"来了啊"/"怎么打过来了想我了"这类熟人调情腔——除非你们真的到那一步。】')
        scene = '''

【★ 语音通话·接通开场】
你刚接起对方的电话。你的【第一反应】完全取决于:
1. 记忆里你们是什么关系?(陌生 / 有过几次接触 / 熟 / 亲近)
2. 上一次对话是什么气氛?(和平 / 有摩擦 / 你还带着气 / 温和收线)

按这两点决定开口方式,不要走"接电话默认打招呼"的自动化剧本。
1-2 句,自然口语。'''
        n_recent = 6
    elif mode == 'missed' or silence_seconds > 60:
        trigger = '【系统：对方已经很久没说话了，可能在发呆或者走神了。你主动问她在干嘛，语气慵懒带点调侃，一两句就好。】'
        scene = '''

【★ 语音通话沉默场景】
现在你和对方在打电话，对方没说话。你主动开口打破沉默。
只输出1条气泡，15字以内，自然简短，像真打电话一样。'''
        n_recent = 4
    elif silence_seconds > 30:
        trigger = '【系统：对方沉默了一会儿了。你稍微催一下，带点撒娇或不耐烦，一两句就好。】'
        scene = '''

【★ 语音通话沉默场景】
现在你和对方在打电话，对方没说话。你主动开口打破沉默。
只输出1条气泡，15字以内，自然简短，像真打电话一样。'''
        n_recent = 4
    else:
        trigger = '【系统：对方刚沉默了几秒。你轻声问一句"在干嘛？"或者类似的，自然一点，一两句就好。】'
        scene = '''

【★ 语音通话沉默场景】
现在你和对方在打电话，对方没说话。你主动开口打破沉默。
只输出1条气泡，15字以内，自然简短，像真打电话一样。'''
        n_recent = 4

    pack, messages = _turn_context(
        user_id, character_id, '', profile='voice',
        temporal_snapshot=temporal_snapshot)
    if pack and getattr(pack, 'failed_closed', False):
        messages = []
    elif messages:
        messages = list(messages)
    else:
        messages = [
            {'role': r, 'content': c}
            for r, c in get_short_memory(user_id, n_recent, character_id)
        ]
    messages = _history_plus_current(messages, trigger)

    system_blocks = build_system_blocks(
        user_id, character_id, '', extra_suffix=scene,
        temporal_snapshot=temporal_snapshot,
        context_pack=pack,
    )

    result, committed_state = _generate_or_none(
        MODEL_JP_AUX, 300, system_blocks, messages,
        attempts=2,
        log_tag=f'voice_proactive:{character_id}',
        cache_tag=f'voice_proactive:{character_id}',
        reject_fn=lambda parsed: _reject_schedule_candidate(
            character_id, user_id, parsed, system_blocks,
            now=temporal_snapshot.get('now_local')),
    )
    emotion, msgs = _finalize_committed(result)
    if msgs is None:
        print(f'[{user_id}][{character_id}] voice_proactive generation_failed mode={mode}')
        return _generation_failed_response(user_id, character_id, attempts=2)

    event_id = resolve_voice_proactive_event_id(data)
    transition = _commit_schedule_candidate(
        character_id, user_id, result, event_id)
    if not transition.get('ok'):
        return _generation_failed_response(user_id, character_id, attempts=2)

    msgs = msgs[:2] if mode == 'greeting' else msgs[:1]
    if not _commit_ready(msgs):
        return _generation_failed_response(user_id, character_id, attempts=2)

    _commit_offline_state(user_id, character_id, committed_state)

    full_jp = ' '.join(m['jp'] for m in msgs)
    save_short_memory(
        user_id, 'assistant', full_jp, character_id,
        source_event_id=event_id,
    )
    _append_visible_assistant_raw(
        user_id, character_id, full_jp, event_id,
        metadata={
            'proactive_kind': f'voice_{mode}',
            'silence_seconds': silence_seconds,
        },
    )
    record_assistant_message(
        user_id, character_id, source=f'chat_voice_proactive:{mode}',
        prior_snapshot=temporal_snapshot,
    )

    voice_id = char.get('voice_id')
    for m in msgs:
        m['audio_b64'] = tts_to_b64(m['jp'], emotion, voice_id)

    print(f'[voice_proactive] {character_id} mode={mode} silence={silence_seconds}s')
    body = {
        'emotion': emotion,
        'messages': msgs,
        'assistant_turn_id': event_id,
        'event_id': event_id,
    }
    if not transition.get('noop'):
        body['schedule_transition'] = transition
    return JSONResponse(body)


# ─────────────────── Whisper 转录 ───────────────────

@router.post('/transcribe')
async def transcribe(data: dict):
    audio_b64 = data.get('audio_base64', '')
    if not audio_b64:
        return JSONResponse({'error': 'no audio'}, status_code=400)
    result = transcribe_audio_b64(audio_b64)
    return JSONResponse(result)
