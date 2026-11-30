# -*- coding: utf-8 -*-
"""把抓下来的主回复请求重放到中转和官方 Anthropic API。

粗检查只去掉代码块围栏后看 json.loads、messages、jp/zh 和假名。
它只是标记，不等于线上的完整校验，也不判断回答对错。

折叠调用 ai_client.fold_system_into_messages，和线上同一份实现。
客户端也只从 ai_client.get_anthropic 取，不在这里直接构造 SDK。
ai_client 只依赖配置和环境变量，不拉起数据库。本脚本不 import route_chat。
"""
from __future__ import annotations

import argparse
import copy
import getpass
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

from ai_client import extract_text, fold_system_into_messages, get_anthropic


_CAPTURE_NAME = re.compile(r'^\d{8}T\d+_[0-9a-f]{8}\.json$')
_FENCE = re.compile(r'^```[a-zA-Z0-9_-]*\s*|\s*```$', re.MULTILINE)
_KANA = re.compile(r'[\u3040-\u309f\u30a0-\u30ff]')
_GROUPS = ('A', 'B', 'C')


def rough_check(text):
    """粗略标记回复形状。不是线上校验，也不表示这轮回答是对的。"""
    stripped = _FENCE.sub('', text or '').strip()
    result = {
        'json_ok': False,
        'has_messages': False,
        'fields_ok': False,
        'jp_has_kana': False,
    }
    try:
        parsed = json.loads(stripped)
    except (TypeError, ValueError, json.JSONDecodeError):
        return result
    result['json_ok'] = True
    messages = parsed.get('messages') if isinstance(parsed, dict) else None
    if not isinstance(messages, list):
        return result
    result['has_messages'] = True
    if not messages or not all(
        isinstance(item, dict) and 'jp' in item and 'zh' in item
        for item in messages
    ):
        return result
    result['fields_ok'] = True
    result['jp_has_kana'] = all(
        isinstance(item.get('jp'), str) and _KANA.search(item['jp'])
        for item in messages
    )
    return result


def _fold(system, messages, enabled):
    import ai_client
    previous = ai_client.FOLD_SYSTEM_INTO_MESSAGES
    ai_client.FOLD_SYSTEM_INTO_MESSAGES = bool(enabled)
    try:
        return fold_system_into_messages(system, messages)
    finally:
        ai_client.FOLD_SYSTEM_INTO_MESSAGES = previous


def build_request(capture, group, model):
    """A/B 按抓取时的折叠和 schema 组请求。C 把人设放回 system。"""
    system = copy.deepcopy(capture.get('system_blocks'))
    messages = copy.deepcopy(capture.get('messages') or [])
    if group == 'C':
        folded_system, folded_messages = system, messages
    else:
        folded_system, folded_messages = _fold(
            system, messages, bool(capture.get('fold_system_into_messages')))
    payload = {
        'model': model,
        'max_tokens': capture.get('max_tokens'),
        'system': folded_system,
        'messages': folded_messages,
    }
    output_config = capture.get('output_config')
    if output_config:
        payload['output_config'] = copy.deepcopy(output_config)
    return payload


def request_chars(payload):
    return len(json.dumps({
        'system': payload.get('system'),
        'messages': payload.get('messages'),
    }, ensure_ascii=False))


def _content_text(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ''
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get('type') == 'text':
            parts.append(block.get('text') or '')
    return ''.join(parts)


def _preview(text, limit=40):
    return (text or '').replace('\n', ' ')[:limit]


def _last_user_preview(messages):
    for message in reversed(messages or []):
        if isinstance(message, dict) and message.get('role') == 'user':
            return _preview(_content_text(message.get('content')))
    return ''


def _usage_value(usage, key):
    if usage is None:
        return 0
    if isinstance(usage, dict):
        value = usage.get(key)
    else:
        value = getattr(usage, key, None)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _schema_unsupported(exc):
    detail = str(exc).lower()
    if isinstance(exc, TypeError) and 'output_config' in detail:
        return True
    status = getattr(exc, 'status_code', None)
    return status == 400 and any(
        token in detail for token in ('output_config', 'json_schema', 'schema'))


def _model_missing(exc):
    status = getattr(exc, 'status_code', None)
    detail = str(exc).lower()
    if status == 404:
        return True
    return 'model' in detail and any(
        token in detail for token in ('not found', 'not_found', 'does not exist'))


def _call_once(client, payload):
    started = time.perf_counter()
    schema_fallback = False
    try:
        response = client.messages.create(**payload)
    except Exception as exc:
        if payload.get('output_config') and _schema_unsupported(exc):
            schema_fallback = True
            retry = dict(payload)
            retry.pop('output_config', None)
            response = client.messages.create(**retry)
        else:
            raise
    elapsed = time.perf_counter() - started
    usage = getattr(response, 'usage', None)
    text = extract_text(response).strip()
    return {
        'text': text,
        'response_model': getattr(response, 'model', None),
        'stop_reason': getattr(response, 'stop_reason', None),
        'elapsed_seconds': elapsed,
        'input_tokens': _usage_value(usage, 'input_tokens'),
        'output_tokens': _usage_value(usage, 'output_tokens'),
        'schema_fallback': schema_fallback,
        'rough_check': rough_check(text),
        'error': None,
    }


def run_group(name, client, payload, runs):
    results = []
    tokens = 0
    for index in range(1, runs + 1):
        try:
            outcome = _call_once(client, payload)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if _model_missing(exc):
                print(
                    f'[prompt_replay] {name} 模型不存在 '
                    f'model={payload.get("model")} '
                    f'status={status if status is not None else "-"} '
                    f'error={type(exc).__name__}'
                )
                results.append({
                    'run': index,
                    'error': 'model_not_found',
                    'error_type': type(exc).__name__,
                    'status': status,
                    'rough_check': None,
                })
                break
            print(
                f'[prompt_replay] {name} run {index} failed '
                f'{type(exc).__name__} status={status if status is not None else "-"}'
            )
            results.append({
                'run': index,
                'error': type(exc).__name__,
                'status': status,
                'rough_check': None,
            })
            continue
        outcome['run'] = index
        tokens += outcome['input_tokens'] + outcome['output_tokens']
        results.append(outcome)
    return results, tokens


def _capture_dir():
    directory = (os.environ.get('PROMPT_CAPTURE_DIR') or '').strip()
    if not directory:
        raise SystemExit('PROMPT_CAPTURE_DIR 未设置')
    return directory


def _load_capture(path):
    with open(path, encoding='utf-8') as handle:
        return json.load(handle)


def list_captures(limit):
    directory = _capture_dir()
    names = [
        name for name in os.listdir(directory)
        if _CAPTURE_NAME.match(name)
    ]
    names.sort(reverse=True)
    selected = names[:limit]
    for name in selected:
        document = _load_capture(os.path.join(directory, name))
        user_preview = _last_user_preview(document.get('messages'))
        reply_preview = _preview(document.get('raw'))
        print(
            f'{document.get("captured_at")}  {name}  '
            f'user={user_preview}  reply={reply_preview}'
        )
    return 0


def _relay_client():
    if not (os.environ.get('ANTHROPIC_KEY') or '').strip():
        raise SystemExit('ANTHROPIC_KEY 未设置')
    # get_anthropic 用 ANTHROPIC_KEY，且不传 base_url，SDK 自己读 ANTHROPIC_BASE_URL。
    return get_anthropic()


def _official_key():
    key = (os.environ.get('OFFICIAL_ANTHROPIC_KEY') or '').strip()
    if key:
        return key
    key = getpass.getpass('Official Anthropic API key: ').strip()
    if not key:
        raise SystemExit('未提供官方 API key')
    return key


def _official_client(key):
    return get_anthropic().with_options(
        api_key=key, base_url='https://api.anthropic.com')


def _confirm(chars, runs, assume_yes):
    print(f'预计输入约 {chars} 字符，每组 {runs} 次，共 3 组')
    if assume_yes:
        return True
    print('输入 y 继续')
    answer = input().strip().lower()
    if answer != 'y':
        print('已取消')
        return False
    return True


def _write_reports(capture, groups, original_raw):
    directory = _capture_dir()
    os.makedirs(directory, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
    stem = f'replay_{stamp}'
    document = {
        'created_at': datetime.now(timezone.utc).isoformat(),
        'source_model': capture.get('model'),
        'original_raw': original_raw,
        'groups': groups,
    }
    json_path = os.path.join(directory, stem + '.json')
    md_path = os.path.join(directory, stem + '.md')
    with open(json_path, 'w', encoding='utf-8') as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2)
    lines = [
        '# 提示词重放',
        '',
        f'- 时间: {document["created_at"]}',
        f'- 抓取模型: {capture.get("model")}',
        '',
        '## 原来的回复',
        '',
        '```',
        original_raw or '',
        '```',
        '',
    ]
    for name in _GROUPS:
        group = groups[name]
        lines.append(f'## {name} {group["label"]}')
        lines.append('')
        lines.append(f'- model: {group["model"]}')
        lines.append(f'- tokens: {group["tokens"]}')
        lines.append('')
        for item in group['runs']:
            lines.append(f'### run {item.get("run")}')
            lines.append('')
            if item.get('error'):
                lines.append(
                    f'- error: {item.get("error")} '
                    f'{item.get("error_type") or ""} '
                    f'status={item.get("status")}'
                )
                lines.append('')
                continue
            lines.append(f'- response.model: {item.get("response_model")}')
            lines.append(f'- stop_reason: {item.get("stop_reason")}')
            lines.append(f'- elapsed_seconds: {item.get("elapsed_seconds")}')
            lines.append(f'- schema_fallback: {item.get("schema_fallback")}')
            lines.append(f'- rough_check: {json.dumps(item.get("rough_check"), ensure_ascii=False)}')
            lines.append('')
            lines.append('```')
            lines.append(item.get('text') or '')
            lines.append('```')
            lines.append('')
    with open(md_path, 'w', encoding='utf-8') as handle:
        handle.write('\n'.join(lines))
    return md_path, json_path


def replay_case(path, runs, relay_model, official_model, assume_yes, clients=None):
    document = _load_capture(path)
    relay_name = relay_model or document.get('model')
    official_name = official_model or document.get('model')
    payloads = {
        'A': build_request(document, 'A', relay_name),
        'B': build_request(document, 'B', official_name),
        'C': build_request(document, 'C', official_name),
    }
    chars = request_chars(payloads['A'])
    if not _confirm(chars, runs, assume_yes):
        return 0
    if clients is None:
        official_key = _official_key()
        clients = {
            'A': _relay_client(),
            'B': _official_client(official_key),
            'C': _official_client(official_key),
        }
    labels = {
        'A': '中转·按抓取折叠',
        'B': '官方·折叠',
        'C': '官方·不折叠',
    }
    groups = {}
    for name in _GROUPS:
        results, tokens = run_group(name, clients[name], payloads[name], runs)
        groups[name] = {
            'label': labels[name],
            'model': payloads[name]['model'],
            'tokens': tokens,
            'runs': results,
        }
        print(f'{name} runs={len(results)} tokens={tokens}')
    md_path, json_path = _write_reports(document, groups, document.get('raw'))
    print(md_path)
    print(json_path)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='重放抓取的主回复请求')
    parser.add_argument('--list', nargs='?', const=20, type=int)
    parser.add_argument('--case')
    parser.add_argument('--runs', type=int, default=3)
    parser.add_argument('--relay-model')
    parser.add_argument('--official-model')
    parser.add_argument('--yes', action='store_true')
    args = parser.parse_args(argv)
    if args.list is not None and args.case:
        raise SystemExit('--list 和 --case 只能选一个')
    if args.list is not None:
        return list_captures(args.list)
    if not args.case:
        parser.error('需要 --list 或 --case')
    path = args.case
    if not os.path.isabs(path):
        candidate = os.path.join(_capture_dir(), path)
        path = candidate if os.path.exists(candidate) else path
    return replay_case(
        path, args.runs, args.relay_model, args.official_model, args.yes)


if __name__ == '__main__':
    sys.exit(main())
