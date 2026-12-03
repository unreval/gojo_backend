"""Reply think v2 adds a knowledge step. Default v1 stays byte-identical."""
from contextlib import redirect_stdout
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / 'gojo_backend'
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import prompt  # noqa: E402
from characters_data._loader import load_core  # noqa: E402
from generation_contract import (  # noqa: E402
    GENERATION_ENVELOPE_SCHEMA_WITH_THINK, generation_schema,
)
from utils import ingest_model_output  # noqa: E402


ANCHOR = (
    '不要输出 <<<OFFLINE_CHARACTER_STATES>>> 或任何内部状态 JSON。那些不是当前协议，用户永远不该看到。'
)
SPEECH = [{'jp': 'そうなんだ', 'zh': '这样啊'}]


def _render_off(emotion_list):
    """render_output_spec before think is inserted. The switch-off oracle."""
    catalog = ''
    try:
        import sticker_registry
        if sticker_registry.is_enabled():
            catalog = sticker_registry.catalog_for_prompt() or ''
    except Exception as exc:
        print(f'[prompt] sticker catalog skipped:{type(exc).__name__}')
        catalog = ''
    text = prompt.OUTPUT_SPEC.format(emotion_list=emotion_list, sticker_catalog=catalog)
    if not catalog:
        text = prompt._strip_sticker_section(text)
    return text


def _insert_v1(text):
    """The pre-change inserter: always THINK_SPEC, same anchor and newline rules."""
    idx = text.find(ANCHOR)
    insert_at = idx + len(ANCHOR)
    if text.startswith('\r\n', insert_at):
        insert_at += 2
    elif text.startswith('\n', insert_at) or text.startswith('\r', insert_at):
        insert_at += 1
    spec = prompt.THINK_SPEC if prompt.THINK_SPEC.endswith('\n') else prompt.THINK_SPEC + '\n'
    return text[:insert_at] + spec + text[insert_at:]


class ReplyThinkVersionTests(unittest.TestCase):
    def test_version_v2_does_not_render_when_the_switch_is_off(self):
        with patch.object(config, 'REPLY_THINK_ENABLED', False), \
                patch.object(config, 'REPLY_THINK_VERSION', 'v2'):
            rendered = prompt.render_output_spec('平静')
        with patch.object(config, 'REPLY_THINK_ENABLED', False), \
                patch.object(config, 'REPLY_THINK_VERSION', 'v1'):
            fully_off = prompt.render_output_spec('平静')
        self.assertEqual(rendered, fully_off)
        self.assertEqual(rendered, _render_off('平静'))
        self.assertNotIn(prompt.THINK_SPEC, rendered)
        self.assertNotIn(prompt.THINK_SPEC_V2, rendered)

    def test_version_v1_matches_the_previous_enabled_render(self):
        with patch.object(config, 'REPLY_THINK_ENABLED', True), \
                patch.object(config, 'REPLY_THINK_VERSION', 'v1'):
            rendered = prompt.render_output_spec('平静')
        self.assertEqual(rendered, _insert_v1(_render_off('平静')))
        self.assertIn(prompt.THINK_SPEC, rendered)
        self.assertNotIn(prompt.THINK_SPEC_V2, rendered)

    def test_version_v2_inserts_its_spec_on_the_next_line(self):
        with patch.object(config, 'REPLY_THINK_ENABLED', True), \
                patch.object(config, 'REPLY_THINK_VERSION', 'v2'):
            rendered = prompt.render_output_spec('平静')
        self.assertNotIn('{{', rendered)
        self.assertIn(prompt.THINK_SPEC_V2, rendered)
        self.assertNotIn(prompt.THINK_SPEC, rendered)
        lines = rendered.splitlines()
        anchor_at = lines.index(ANCHOR)
        spec_lines = prompt.THINK_SPEC_V2.splitlines()
        self.assertEqual(lines[anchor_at + 1:anchor_at + 1 + len(spec_lines)], spec_lines)

    def test_unknown_version_renders_v1_and_logs(self):
        captured = io.StringIO()
        with patch.object(config, 'REPLY_THINK_ENABLED', True), \
                patch.object(config, 'REPLY_THINK_VERSION', 'xyz'), \
                redirect_stdout(captured):
            rendered = prompt.render_output_spec('平静')
        self.assertEqual(rendered, _insert_v1(_render_off('平静')))
        self.assertIn(prompt.THINK_SPEC, rendered)
        self.assertNotIn(prompt.THINK_SPEC_V2, rendered)
        self.assertEqual(
            captured.getvalue().count('[prompt] unknown think version=xyz, using v1'),
            1)

    def test_v2_text_names_no_character_and_no_topic_example(self):
        text = prompt.THINK_SPEC_V2
        data_dir = BACKEND / 'characters_data'
        character_ids = sorted(
            path.name for path in data_dir.iterdir()
            if path.is_dir() and (path / 'core.py').is_file()
        )
        self.assertGreaterEqual(len(character_ids), 1)
        for character_id in character_ids:
            self.assertNotIn(character_id, text)
            core = load_core(character_id)
            name = core['name']
            self.assertTrue(name)
            self.assertNotIn(name, text)
        self.assertNotIn('香水', text)
        self.assertNotIn('奶茶', text)

    def test_strip_think_logs_two_hundred_characters(self):
        think = '知' * 200
        raw = json.dumps(
            {'think': think, 'emotion': '平静', 'messages': SPEECH},
            ensure_ascii=False,
        )
        captured = io.StringIO()
        with redirect_stdout(captured):
            _visible, parsed, _state = ingest_model_output(raw)
        self.assertNotIn('think', parsed)
        self.assertEqual(parsed['messages'], SPEECH)
        logged = captured.getvalue()
        self.assertIn('chars=200', logged)
        self.assertIn(think, logged)

    def test_schema_ignores_the_think_version(self):
        for version in ('v1', 'v2'):
            with self.subTest(version=version):
                with patch.object(config, 'REPLY_THINK_ENABLED', True), \
                        patch.object(config, 'REPLY_THINK_VERSION', version):
                    self.assertIs(
                        generation_schema(),
                        GENERATION_ENVELOPE_SCHEMA_WITH_THINK)


if __name__ == '__main__':
    unittest.main()
