"""Drama-3 emotion tags. requests.post is patched; no live Fish API."""
import unittest
from unittest.mock import MagicMock, patch

import config
import tts


SAMPLE = 'へえ、よかったじゃん。'
LONG = 'あいうえおかきくけこさしすせそたちつてとな。にぬねのはひふへほ。'

CONFIRMED = {
    '开心': '[cheerful]',
    '温柔': '[soft]',
    '认真': '[serious]',
    '疑惑': '[puzzled]',
    '悲伤': '[sad]',
    '激动': '[excited]',
}
EMPTY = ('调皮', '嘲讽', '自信', '平静')

BEFORE_PROSODY = {
    '平静': (1.15, 0),
    '温柔': (1.15, -2),
    '悲伤': (1.15, -4),
    '认真': (1.15, 1),
    '疑惑': (1.15, 0),
    '开心': (1.30, 2),
    '调皮': (1.30, 2),
    '自信': (1.20, 2),
    '嘲讽': (1.25, 2),
    '激动': (1.45, 5),
    '愤怒': (1.30, 6),
}
BEFORE_KEYS = frozenset(BEFORE_PROSODY)
BODY_KEYS = frozenset({
    'text', 'reference_id', 'format', 'latency', 'chunk_length',
    'temperature', 'top_p', 'mp3_bitrate', 'prosody',
})


def _chunk_length(text: str) -> int:
    text_len = len(text)
    if text_len < 15:
        return 100
    if text_len < 30:
        return 150
    return 200


class FishEmotionTagDrama3Tests(unittest.TestCase):
    def _post(self, text, emotion, voice_id='vid'):
        response = MagicMock()
        response.status_code = 200
        response.iter_content.return_value = [b'audio']
        response.text = ''
        with patch('requests.post', return_value=response) as post:
            audio = tts.fish_tts(text, emotion, voice_id)
        self.assertEqual(audio, b'audio')
        self.assertEqual(post.call_count, 1)
        args, kwargs = post.call_args
        self.assertEqual(args, ('https://api.fish.audio/v1/tts',))
        self.assertIs(kwargs['stream'], True)
        return kwargs['headers'], kwargs['json']

    def _assert_unchanged_fields(self, headers, body, text, emotion):
        self.assertEqual(set(headers), {'Authorization', 'Content-Type', 'model'})
        self.assertEqual(headers['Authorization'], f'Bearer {config.FISH_KEY}')
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertEqual(headers['model'], tts.FISH_MODEL)
        self.assertEqual(set(body), set(BODY_KEYS))
        speed, volume = BEFORE_PROSODY[emotion]
        self.assertEqual(body['reference_id'], 'vid')
        self.assertEqual(body['format'], 'mp3')
        self.assertEqual(body['latency'], 'normal')
        self.assertEqual(body['chunk_length'], _chunk_length(text))
        self.assertEqual(body['temperature'], 0.4)
        self.assertEqual(body['top_p'], 0.7)
        self.assertEqual(body['mp3_bitrate'], 128)
        self.assertEqual(set(body['prosody']), {'speed', 'volume'})
        self.assertEqual(body['prosody']['speed'], speed)
        self.assertEqual(body['prosody']['volume'], volume)
        self.assertEqual(tts.TTS_TEMPERATURE, 0.4)
        self.assertEqual(tts.TTS_TOP_P, 0.7)
        self.assertEqual(tts.TAG_REPEAT_EVERY, 22)
        self.assertEqual(tts.EMOTION_PROSODY, BEFORE_PROSODY)

    def test_tag_keys_match_prosody_keys(self):
        self.assertEqual(set(tts.FISH_EMOTION_TAG), set(tts.EMOTION_PROSODY))
        self.assertEqual(set(tts.FISH_EMOTION_TAG), set(BEFORE_KEYS))
        self.assertEqual(len(tts.FISH_EMOTION_TAG), 11)

    def test_confirmed_drama3_tags_prefix_the_request_text(self):
        for emotion, tag in CONFIRMED.items():
            with self.subTest(emotion=emotion):
                headers, body = self._post(SAMPLE, emotion)
                self.assertTrue(body['text'].startswith(f'。 {tag} '))
                self._assert_unchanged_fields(headers, body, SAMPLE, emotion)

    def test_intentionally_empty_emotions_send_no_bracket(self):
        for emotion in EMPTY:
            with self.subTest(emotion=emotion):
                headers, body = self._post(SAMPLE, emotion)
                self.assertNotIn('[', body['text'])
                self.assertEqual(body['text'], f'。 {SAMPLE}')
                self._assert_unchanged_fields(headers, body, SAMPLE, emotion)

    def test_anger_still_uses_angry_tag(self):
        headers, body = self._post(SAMPLE, '愤怒')
        self.assertEqual(tts.FISH_EMOTION_TAG['愤怒'], '[angry]')
        self.assertTrue(body['text'].startswith('。 [angry] '))
        self.assertEqual(body['text'], f'。 [angry] {SAMPLE}')
        self._assert_unchanged_fields(headers, body, SAMPLE, '愤怒')

    def test_long_cheerful_text_repeats_tag_on_sentence_boundary(self):
        self.assertGreater(len(LONG), 22)
        self.assertGreaterEqual(LONG.count('。'), 2)
        headers, body = self._post(LONG, '开心')
        expected = (
            '。 [cheerful] あいうえおかきくけこさしすせそたちつてとな。'
            ' [cheerful] にぬねのはひふへほ。'
        )
        self.assertEqual(body['text'], expected)
        self.assertEqual(body['text'].count('[cheerful]'), 2)
        self._assert_unchanged_fields(headers, body, LONG, '开心')
