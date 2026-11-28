"""蚂蚁百灵 ASR 测试：双路转写（audio-flash 主路 + asr-tiny 兜底）+ /api/chat/speech_to_text 路由守卫

主路 Ming-3.0-audio-flash 走 chat 接口传音频（数字直接出阿拉伯数字）；兜底 Ming-3.0-asr-tiny
走 OpenAI 兼容 transcriptions 接口。上游仅收 wav/mp3，≤10MB、≤30 秒；所有失败路径都返回 None，
由路由层转成用户可读提示。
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

    def test_flash_primary_success(self):
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch.object(ai_client, '_transcribe_via_flash', return_value='空腹6.5') as mock_flash, \
             patch.object(ai_client, '_transcribe_via_asr_tiny') as mock_tiny:
            assert call_speech_to_text(_TINY_WAV) == '空腹6.5'
            mock_flash.assert_called_once_with(_TINY_WAV, filename='recording.wav')
            mock_tiny.assert_not_called()

    def test_flash_cleans_language_prefix(self):
        """audio-flash 输出带语言标签前缀（Chinese\t...），必须清洗掉"""
        assert ai_client._clean_transcript('Chinese\t今天早上空腹血糖6.25') == '今天早上空腹血糖6.25'
        assert ai_client._clean_transcript('  English\thello  ') == 'hello'
        assert ai_client._clean_transcript('正常没有前缀') == '正常没有前缀'

    def test_flash_empty_falls_back_to_asr_tiny(self):
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch.object(ai_client, '_transcribe_via_flash', return_value=None) as mock_flash, \
             patch.object(ai_client, '_transcribe_via_asr_tiny', return_value='兜底文本') as mock_tiny:
            assert call_speech_to_text(_TINY_WAV) == '兜底文本'
            mock_flash.assert_called_once()
            mock_tiny.assert_called_once_with(_TINY_WAV, filename='recording.wav', language='zh')

    def test_flash_exception_falls_back(self):
        def boom(*a, **k):
            raise RuntimeError('网络断了')
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch.object(ai_client, '_transcribe_via_flash', side_effect=boom), \
             patch.object(ai_client, '_transcribe_via_asr_tiny', return_value='兜底') as mock_tiny:
            assert call_speech_to_text(_TINY_WAV) == '兜底'
            mock_tiny.assert_called_once()

    def test_both_paths_fail_returns_none(self):
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch.object(ai_client, '_transcribe_via_flash', return_value=None), \
             patch.object(ai_client, '_transcribe_via_asr_tiny', return_value=None):
            assert call_speech_to_text(_TINY_WAV) is None

    def test_asr_error_state_is_isolated_between_threads(self):
        import threading

        ai_client._set_asr_error('rate_limited')
        other_thread_errors = []
        thread = threading.Thread(target=lambda: other_thread_errors.append(ai_client.get_last_asr_error()))
        thread.start()
        thread.join()
        assert other_thread_errors == ['']
        assert ai_client.get_last_asr_error() == 'rate_limited'
        ai_client._set_asr_error('')


class TestTranscribeEndpoints:
    def test_flash_uses_chat_endpoint_with_audio(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {'choices': [{'message': {'content': 'Chinese\t空腹6.5'}}]}
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch.object(ai_client.settings, 'ANTLING_BASE_URL', 'https://api.ant-ling.com'), \
             patch.object(ai_client.settings, 'ANTLING_TRANSCRIBE_MODEL', 'Ming-3.0-audio-flash'), \
             patch('ai_client.httpx.post', return_value=resp) as mock_post:
            assert ai_client._transcribe_via_flash(_TINY_WAV) == '空腹6.5'
        args, kwargs = mock_post.call_args
        assert args[0] == 'https://api.ant-ling.com/v1/chat/completions'
        assert kwargs['json']['model'] == 'Ming-3.0-audio-flash'
        assert kwargs['json']['temperature'] == 0
        assert kwargs['json']['messages'][0]['content'][1]['input_audio']['format'] == 'wav'

    def test_tiny_uses_transcriptions_endpoint(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {'text': ' 空腹6.5 '}
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch.object(ai_client.settings, 'ANTLING_BASE_URL', 'https://api.ant-ling.com'), \
             patch.object(ai_client.settings, 'ANTLING_ASR_MODEL', 'Ming-3.0-asr-tiny'), \
             patch('ai_client.httpx.post', return_value=resp) as mock_post:
            assert ai_client._transcribe_via_asr_tiny(_TINY_WAV) == '空腹6.5'
        args, kwargs = mock_post.call_args
        assert args[0] == 'https://api.ant-ling.com/v1/audio/transcriptions'
        assert kwargs['headers']['Authorization'] == 'Bearer k'
        assert kwargs['data']['model'] == 'Ming-3.0-asr-tiny'
        assert kwargs['data']['language'] == 'zh'
        assert kwargs['files']['file'][2] == 'audio/wav'

    def test_tiny_non_200_returns_none(self):
        resp = MagicMock(status_code=401, text='unauthorized')
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'bad'), \
             patch('ai_client.httpx.post', return_value=resp):
            assert ai_client._transcribe_via_asr_tiny(_TINY_WAV) is None

    def test_mp3_gets_correct_mime_label(self):
        """mp3 不能被冒充成 wav 上传（mime 必须跟实际内容一致）"""
        resp = MagicMock(status_code=200)
        resp.json.return_value = {'choices': [{'message': {'content': 'hello'}}]}
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch('ai_client.httpx.post', return_value=resp) as mock_post:
            ai_client._transcribe_via_flash(_TINY_WAV, filename='rec.mp3')
        audio = mock_post.call_args.kwargs['json']['messages'][0]['content'][1]['input_audio']
        assert audio['format'] == 'mp3'

        resp2 = MagicMock(status_code=200)
        resp2.json.return_value = {'text': 'ok'}
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch('ai_client.httpx.post', return_value=resp2) as mock_post2:
            ai_client._transcribe_via_asr_tiny(_TINY_WAV, filename='rec.mp3')
        assert mock_post2.call_args.kwargs['files']['file'][2] == 'audio/mpeg'

    def test_flash_non_200_returns_none(self):
        resp = MagicMock(status_code=500, text='boom')
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch('ai_client.httpx.post', return_value=resp):
            assert ai_client._transcribe_via_flash(_TINY_WAV) is None
        assert ai_client.get_last_asr_error() == 'unavailable'

    def test_json_429_is_rate_limited_on_both_paths(self):
        """标准 429 JSON 也是限流，不能只认 WAF 的 HTML 页面"""
        for transcribe in (ai_client._transcribe_via_flash, ai_client._transcribe_via_asr_tiny):
            resp = MagicMock(status_code=429, text='{"error":"too many requests"}')
            with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
                 patch('ai_client.httpx.post', return_value=resp):
                assert transcribe(_TINY_WAV) is None
            assert ai_client.get_last_asr_error() == 'rate_limited'

    def test_non_html_403_is_not_mislabeled_as_rate_limit(self):
        resp = MagicMock(status_code=403, text='{"error":"forbidden"}')
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch('ai_client.httpx.post', return_value=resp):
            assert ai_client._transcribe_via_flash(_TINY_WAV) is None
        assert ai_client.get_last_asr_error() == 'unavailable'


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
             patch.object(ai_client, 'call_speech_to_text', return_value=None), \
             patch.object(ai_client, 'get_last_asr_error', return_value=''):
            res = client_authenticated.post(
                '/api/chat/speech_to_text',
                data={'audio': (io.BytesIO(_TINY_WAV), 'recording.wav')},
                content_type='multipart/form-data')
            assert res.status_code == 502

    def test_429_when_waf_rate_limited(self, client_authenticated, isolate_db):
        """上游限流要给出准确的稍后重试提示"""
        with patch.object(ai_client.settings, 'ANTLING_API_KEY', 'k'), \
             patch.object(ai_client, 'call_speech_to_text', return_value=None), \
             patch.object(ai_client, 'get_last_asr_error', return_value='rate_limited'):
            res = client_authenticated.post(
                '/api/chat/speech_to_text',
                data={'audio': (io.BytesIO(_TINY_WAV), 'recording.wav')},
                content_type='multipart/form-data')
            assert res.status_code == 429
            assert '限流' in res.get_json()['message']


class TestSpeechRecordingFrontend:
    """录音视觉状态必须明确、稳定，不能再用像故障一样的跳动动画。"""

    def test_recording_has_stable_stop_button_timer_and_busy_copy(self):
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        html = (root / 'templates/index.html').read_text(encoding='utf-8')
        js = (root / 'static/js/app.js').read_text(encoding='utf-8')
        css = (root / 'static/css/main.css').read_text(encoding='utf-8')

        for element_id in ('speechBtnLabel', 'speechStatus', 'speechStatusText', 'speechStatusHint', 'speechElapsed'):
            assert f'id="{element_id}"' in html
        assert "recording: '停止'" in js
        assert "busy: '识别中'" in js
        assert "speechStatusText.textContent = '● 录音中'" in js
        assert "recordClockTimer = setInterval(updateRecordingElapsed, 1000)" in js
        assert '#speechBtn[data-state="recording"]' in css
        assert 'beat-animation' not in js + html + css

    def test_recording_state_clears_clock_and_respects_reduced_motion(self):
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        js = (root / 'static/js/app.js').read_text(encoding='utf-8')
        css = (root / 'static/css/main.css').read_text(encoding='utf-8')

        assert 'clearInterval(recordClockTimer)' in js
        assert 'clearRecordingClock();\n        speechBtn.disabled = isSpeechBusy;' in js
        assert '@media (prefers-reduced-motion: reduce)' in css
        assert '#speechBtn .spinner-border { animation: none; }' in css
