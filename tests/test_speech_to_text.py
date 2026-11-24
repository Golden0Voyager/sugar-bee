"""蚂蚁百灵 ASR 测试：ai_client.call_speech_to_text 行为 + /api/chat/speech_to_text 路由守卫

上游接口（OpenAI 兼容 audio/transcriptions）：仅收 wav/mp3，≤10MB、≤30 秒；
所有失败路径（未配 key / 鉴权失败 / 上游异常 / 空文本）都返回 None，由路由层转成用户可读提示。
"""
import io
from unittest.mock import MagicMock, patch

import ai_client
from ai_client import call_speech_to_text

_TINY_WAV = b'RIFF....WAVEfmt '  # 路由层只看大小与扩展名，不解析内容；ASR 调用在测试里被 mock


class TestCallSpeechToText:
    def test_missing_key_returns_none_without_http(self):
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', ''), \
             patch('ai_client.httpx.post') as mock_post:
            assert call_speech_to_text(_TINY_WAV) is None
            mock_post.assert_not_called()

    def test_success_returns_text(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {'text': ' 空腹6.5，跑步5公里 ', 'id': 'x'}
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch.object(ai_client.settings, 'ANTLING_BASE_URL', 'https://api.ant-ling.com'), \
             patch.object(ai_client.settings, 'ANTLING_ASR_MODEL', 'Ming-3.0-asr-tiny'), \
             patch('ai_client.httpx.post', return_value=resp) as mock_post:
            assert call_speech_to_text(_TINY_WAV) == '空腹6.5，跑步5公里'
        args, kwargs = mock_post.call_args
        assert args[0] == 'https://api.ant-ling.com/v1/audio/transcriptions'
        assert kwargs['headers']['Authorization'] == 'Bearer k'
        assert kwargs['data']['model'] == 'Ming-3.0-asr-tiny'
        assert kwargs['data']['language'] == 'zh'
        assert kwargs['files']['file'][2] == 'audio/wav'

    def test_auth_failure_returns_none(self):
        resp = MagicMock(status_code=401, text='unauthorized')
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'bad'), \
             patch('ai_client.httpx.post', return_value=resp):
            assert call_speech_to_text(_TINY_WAV) is None

    def test_upstream_error_returns_none(self):
        resp = MagicMock(status_code=500, text='boom')
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch('ai_client.httpx.post', return_value=resp):
            assert call_speech_to_text(_TINY_WAV) is None

    def test_empty_text_returns_none(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {'text': '  '}
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch('ai_client.httpx.post', return_value=resp):
            assert call_speech_to_text(_TINY_WAV) is None

    def test_network_exception_returns_none(self):
        import httpx
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch('ai_client.httpx.post', side_effect=httpx.ConnectError('blocked')):
            assert call_speech_to_text(_TINY_WAV) is None


class TestSpeechToTextRoute:
    def test_requires_login(self, client):
        assert client.post('/api/chat/speech_to_text').status_code in (302, 401)

    def test_503_without_key(self, client_authenticated, isolate_db):
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', ''):
            res = client_authenticated.post('/api/chat/speech_to_text', data={})
            assert res.status_code == 503
            assert 'ANTLING_API_KEY' in res.get_json()['message']

    def test_400_without_file(self, client_authenticated, isolate_db):
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'):
            res = client_authenticated.post('/api/chat/speech_to_text', data={})
            assert res.status_code == 400

    def test_400_rejects_non_wav_format(self, client_authenticated, isolate_db):
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'):
            res = client_authenticated.post(
                '/api/chat/speech_to_text',
                data={'audio': (io.BytesIO(_TINY_WAV), 'recording.webm')},
                content_type='multipart/form-data')
            assert res.status_code == 400
            assert 'wav' in res.get_json()['message']

    def test_413_oversize(self, client_authenticated, isolate_db):
        big = _TINY_WAV + b'0' * (11 * 1024 * 1024)
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'):
            res = client_authenticated.post(
                '/api/chat/speech_to_text',
                data={'audio': (io.BytesIO(big), 'recording.wav')},
                content_type='multipart/form-data')
            assert res.status_code == 413

    def test_200_returns_text(self, client_authenticated, isolate_db):
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch.object(ai_client, 'call_speech_to_text', return_value='空腹6.5'):
            res = client_authenticated.post(
                '/api/chat/speech_to_text',
                data={'audio': (io.BytesIO(_TINY_WAV), 'recording.wav')},
                content_type='multipart/form-data')
            assert res.status_code == 200
            assert res.get_json()['data']['text'] == '空腹6.5'

    def test_502_when_asr_returns_none(self, client_authenticated, isolate_db):
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch.object(ai_client, 'call_speech_to_text', return_value=None):
            res = client_authenticated.post(
                '/api/chat/speech_to_text',
                data={'audio': (io.BytesIO(_TINY_WAV), 'recording.wav')},
                content_type='multipart/form-data')
            assert res.status_code == 502
