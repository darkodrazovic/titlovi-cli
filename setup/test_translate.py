import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import titlovi as t
import translate as tr


def srt(lines):
    return ''.join(f'{i}\n00:{i // 60:02d}:{i % 60:02d},000 --> 00:{i // 60:02d}:{i % 60:02d},900\n{text}\n\n'
                   for i, text in enumerate(lines, 1))


class FakeClaude:
    """Zamena za `claude -p`: „prevodi“ dodavanjem prefiksa SR: svakoj replici."""

    def __init__(self, drop=False, error=None, structured=True):
        self.calls = []
        self.drop, self.error, self.structured = drop, error, structured

    def __call__(self, command, input, **kwargs):
        self.calls.append((command, input, kwargs))
        if self.error:
            reply = {'type': 'result', 'is_error': True, 'result': self.error}
            return SimpleNamespace(returncode=1, stdout=json.dumps(reply), stderr='')
        items = json.loads(input[input.index('Prevedi ove replike:\n') + 21:])
        if self.drop:
            items = items[1:]
        data = {'lines': [{'id': item['id'], 'text': 'SR:' + item['text']} for item in items]}
        reply = {'type': 'result', 'is_error': False}
        if self.structured:
            reply.update(result='', structured_output=data)
        else:
            reply.update(result=json.dumps(data))
        return SimpleNamespace(returncode=0, stdout=json.dumps(reply), stderr='')


class TestTranslate(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.video = self.dir / 'Neki.Film.2020.720p.WEBRip.mkv'
        self.video.write_bytes(b'v')
        self.out = self.dir / 'Neki.Film.2020.720p.WEBRip.sr.ai.srt'
        self.enterContext(patch('builtins.print'))
        self.enterContext(patch('titlovi.probe', return_value=(23.976, 3600.0, frozenset())))
        self.enterContext(patch('titlovi.setting', return_value=None))
        self.enterContext(patch('translate.claude_path', return_value='/usr/bin/claude'))
        self.api = Mock()
        self.choose = self.enterContext(patch('titlovi.choose', return_value=None))

    def run_video(self, claude=None):
        claude = claude or FakeClaude()
        with patch('translate.subprocess.run', claude):
            return tr.translate_video(self.video, lambda: self.api)

    def english(self, lines):
        (self.dir / 'Neki.Film.2020.720p.WEBRip.en.srt').write_text(srt(lines))

    def test_parse_and_write(self):
        cues = tr.parse_srt('\ufeff1\r\n00:00:01,000 --> 00:00:02,000\r\nJedan\r\nDva\r\n\r\n2\r\n00:00:03,000 --> 00:00:04,000\r\nTri\r\n')
        self.assertEqual(cues, [('00:00:01,000 --> 00:00:02,000', 'Jedan\nDva'), ('00:00:03,000 --> 00:00:04,000', 'Tri')])
        self.assertEqual(tr.parse_srt(tr.write_srt(cues)), cues)

    def test_subtitle_language(self):
        plain = self.dir / 'Neki.Film.2020.720p.WEBRip.srt'
        plain.write_text(srt(['What is it? You and the dog, the end of it.'] * 30))
        self.assertEqual(tr.subtitle_language(self.video, plain), 'en')
        plain.write_text(srt(['Šta je to? Da li si ti to video, ne znam da li je.'] * 30))
        self.assertEqual(tr.subtitle_language(self.video, plain), 'target')
        self.assertEqual(tr.subtitle_language(self.video, self.dir / 'Neki.Film.2020.720p.WEBRip.hrv.srt'), 'target')
        self.assertEqual(tr.subtitle_language(self.video, self.dir / 'Neki.Film.2020.720p.WEBRip.eng.srt'), 'en')
        self.assertIsNone(tr.subtitle_language(self.video, self.dir / 'Neki.Film.2020.720p.WEBRip.de.srt'))

    def test_skips_when_target_exists(self):
        self.out.write_text(srt(['x']))
        claude = FakeClaude()
        self.assertEqual(self.run_video(claude), 'preskočen')
        self.assertEqual(claude.calls, [])
        self.out.unlink()
        with patch('titlovi.probe', return_value=(25.0, 3600.0, frozenset({'hr'}))):
            self.assertEqual(self.run_video(claude), 'preskočen')
        self.choose.assert_not_called()

    def test_downloads_real_subtitle_instead_of_translating(self):
        self.choose.return_value = ('sr', 7)
        claude = FakeClaude()
        with patch('titlovi.download') as download, patch('titlovi.finish') as finish:
            self.assertEqual(self.run_video(claude), 'preuzet')
        download.assert_called_once_with(self.api, 7, self.dir / 'Neki.Film.2020.720p.WEBRip.sr.srt')
        finish.assert_called_once()
        self.assertEqual(claude.calls, [])
        self.assertEqual(self.choose.call_args.args[2], ['hr', 'sr', 'bs'])

    def test_translates_local_english_in_chunks(self):
        self.english([f'Line {i}' for i in range(tr.CHUNK + 5)] + ['Subtitles by www.example.org'])
        claude = FakeClaude()
        with patch.dict(tr.os.environ, ANTHROPIC_API_KEY='tajna'):
            self.assertEqual(self.run_video(claude), 'preveden')
        out = tr.parse_srt(self.out.read_text())
        self.assertEqual(len(out), tr.CHUNK + 5)  # reklama izbačena
        self.assertEqual(out[0], ('00:00:01,000 --> 00:00:01,900', 'SR:Line 0'))
        self.assertEqual(out[-1][1], f'SR:Line {tr.CHUNK + 4}')
        self.assertEqual(len(claude.calls), 2)
        command, prompt, kwargs = claude.calls[0]
        self.assertEqual(command[:2], ['/usr/bin/claude', '-p'])
        self.assertIn('--no-session-persistence', command)
        self.assertEqual(command[command.index('--tools') + 1], '')
        self.assertNotIn('--model', command)
        self.assertNotIn('ANTHROPIC_API_KEY', kwargs['env'])  # pretplata, ne API nalog
        self.assertNotEqual(kwargs['cwd'], str(self.dir))
        self.assertIn('Neki Film (2020)', prompt)

    def test_text_result_and_model_setting(self):
        self.english(['Hello there.'])
        claude = FakeClaude(structured=False)
        with patch('titlovi.setting', return_value='sonnet'):
            self.assertEqual(self.run_video(claude), 'preveden')
        command = claude.calls[0][0]
        self.assertEqual(command[command.index('--model') + 1], 'sonnet')
        self.assertIn('SR:Hello there.', self.out.read_text())

    def test_failures(self):
        self.english(['One.', 'Two.'])
        with self.assertRaises(tr.TranslationError) as error:
            self.run_video(FakeClaude(drop=True))
        self.assertFalse(error.exception.fatal)
        with self.assertRaises(tr.TranslationError) as error:
            self.run_video(FakeClaude(error='Usage limit reached'))
        self.assertTrue(error.exception.fatal)
        with patch('translate.subprocess.run', side_effect=subprocess.TimeoutExpired('claude', 1)), \
                self.assertRaises(tr.TranslationError):
            tr.translate_video(self.video, lambda: self.api)
        self.assertFalse(self.out.exists())

    def test_embedded_then_opensubtitles_english(self):
        with patch('translate.embedded_english', return_value=3), \
                patch('translate.extract_embedded', return_value=srt(['From the movie.'])) as extract:
            self.assertEqual(self.run_video(), 'preveden')
        extract.assert_called_once_with(self.video, 3)
        self.out.unlink()
        self.choose.side_effect = [None, ('en', 9)]

        def fake_download(api, file_id, target):
            target.write_text(srt(['Downloaded.']))
        with patch('translate.embedded_english', return_value=None), \
                patch('titlovi.download', side_effect=fake_download), patch('titlovi.repair') as repair:
            self.assertEqual(self.run_video(), 'preveden')
        repair.assert_called_once()
        self.assertIn('SR:Downloaded.', self.out.read_text())

    def test_no_english_source(self):
        with patch('translate.embedded_english', return_value=None):
            self.assertEqual(self.run_video(), 'preskočen')
        self.assertFalse(self.out.exists())

    def test_cli(self):
        with self.video.open('wb') as stream:
            stream.truncate(t.MIN_VIDEO_BYTES)
        self.english(['Hi.'])
        with patch('sys.argv', ['titlovi', '--translate', str(self.dir)]), patch('titlovi.API'), \
                patch('translate.subprocess.run', FakeClaude()):
            self.assertEqual(t.main(), 0)
        self.assertTrue(self.out.exists())
        with patch('sys.argv', ['titlovi', '--prevedi', str(self.dir)]), \
                patch('translate.claude_path', return_value=None), patch('sys.stderr'), \
                self.assertRaises(SystemExit) as exit_:
            t.main()
        self.assertEqual(exit_.exception.code, 1)
