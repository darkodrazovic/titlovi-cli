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
        self.glossary_calls = []
        self.drop, self.error, self.structured = drop, error, structured

    def __call__(self, command, input, **kwargs):
        if 'Prevedi ove replike' not in input:
            self.glossary_calls.append(input)
            data = {'terms': [{'source': 'Day', 'target': f'DAN{len(self.glossary_calls)}'}], 'notes': ['Ana je žena.']}
            return SimpleNamespace(returncode=0, stdout=json.dumps({'structured_output': data}), stderr='')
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
        self.enterContext(patch('translate.GLOSSARY_DIR', self.dir / 'recnik'))
        self.audio = self.enterContext(patch('translate.audio_language', return_value=None))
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
        with patch('translate.embedded_sources', return_value={'fr': 2, 'en': 3}), \
                patch('translate.extract_embedded', return_value=srt(['From the movie.'])) as extract:
            self.assertEqual(self.run_video(), 'preveden')
        extract.assert_called_once_with(self.video, 3)
        self.out.unlink()
        self.choose.side_effect = [None, ('en', 9)]

        def fake_download(api, file_id, target, lang=None):
            target.write_text(srt(['Downloaded.']))
        with patch('translate.embedded_sources', return_value={}), \
                patch('titlovi.download', side_effect=fake_download), patch('titlovi.repair') as repair:
            self.assertEqual(self.run_video(), 'preveden')
        repair.assert_called_once()
        self.assertIn('SR:Downloaded.', self.out.read_text())

    def test_fallback_language_from_opensubtitles(self):
        self.choose.side_effect = [None, None, ('es', 9)]

        def fake_download(api, file_id, target, lang=None):
            self.assertEqual(lang, 'es')
            target.write_text(srt(['¿Qué pasa, señor?', 'Subtítulos por Pepe']))
        claude = FakeClaude()
        with patch('translate.embedded_sources', return_value={}), \
                patch('titlovi.download', side_effect=fake_download), patch('titlovi.repair') as repair:
            self.assertEqual(self.run_video(claude), 'preveden')
        repair.assert_called_once()
        self.assertEqual([call.args[2] for call in self.choose.call_args_list],
                         [['hr', 'sr', 'bs'], ['en'], ['fr', 'es', 'ru', 'it']])
        command = claude.calls[0][0]
        self.assertIn('sa španskog na srpski', command[command.index('--system-prompt') + 1])
        self.assertEqual([text for _, text in tr.parse_srt(self.out.read_text())], ['SR:¿Qué pasa, señor?'])
        self.assertEqual(sorted(self.dir.iterdir()), sorted([self.video, self.out]))  # strani titl ne ostaje

    def test_any_language_is_last_resort(self):
        self.choose.side_effect = [None, None, None, ('pt-BR', 9)]
        claude = FakeClaude()
        with patch('translate.embedded_sources', return_value={}), patch('titlovi.repair'), \
                patch('titlovi.download', side_effect=lambda a, i, target, lang: target.write_text(srt(['Olá.']))):
            self.assertEqual(self.run_video(claude), 'preveden')
        self.assertEqual(self.choose.call_args.args[2], [t.ANY_LANGUAGE])
        command = claude.calls[0][0]
        self.assertIn('sa jezika sa oznakom „pt-BR“ na srpski', command[command.index('--system-prompt') + 1])

    def test_failed_fallback_leaves_no_subtitle(self):
        self.choose.side_effect = [None, None, ('fr', 9)]
        with patch('translate.embedded_sources', return_value={}), patch('titlovi.repair'), \
                patch('titlovi.download', side_effect=lambda a, i, target, lang: target.write_text(srt(['Oui.']))), \
                self.assertRaises(tr.TranslationError):
            self.run_video(FakeClaude(error='Usage limit reached'))
        self.assertIsNone(t.existing_subtitle(self.video))

    def test_local_fallback_only_without_english(self):
        (self.dir / 'Neki.Film.2020.720p.WEBRip.fr.srt').write_bytes(srt(['Où est le garçon ?']).encode('cp1252'))
        with patch('translate.embedded_sources', return_value={}):
            self.assertEqual(self.run_video(), 'preveden')
        self.assertIn('SR:Où est le garçon ?', self.out.read_text())
        self.out.unlink()
        self.english(['Where is the boy?'])
        self.assertEqual(self.run_video(), 'preveden')
        self.assertIn('SR:Where is the boy?', self.out.read_text())

    def test_spoken_language_first(self):
        self.english(['Hello.'])
        (self.dir / 'Neki.Film.2020.720p.WEBRip.fr.srt').write_text(srt(['Bonjour.']))
        self.audio.return_value = 'fr'
        with patch('translate.embedded_sources', return_value={}):
            self.assertEqual(self.run_video(), 'preveden')
        self.assertIn('SR:Bonjour.', self.out.read_text())

    def test_glossary_for_movie(self):
        self.english([f'Line {i}' for i in range(tr.CHUNK + 5)])
        claude = FakeClaude()
        self.run_video(claude)
        self.assertEqual(len(claude.glossary_calls), 1)
        self.assertTrue(all('DAN1' in prompt and 'Ana je žena.' in prompt for _, prompt, _ in claude.calls))
        self.assertFalse(tr.GLOSSARY_DIR.exists())
        self.out.unlink()
        self.english(['Short.'])
        claude = FakeClaude()
        self.run_video(claude)
        self.assertEqual(claude.glossary_calls, [])

    def test_glossary_kept_between_episodes(self):
        claude = FakeClaude()
        for number in (1, 2):
            self.video = self.dir / f'Serija.S01E0{number}.mkv'
            self.video.write_bytes(b'v')
            self.video.with_suffix('.en.srt').write_text(srt(['Day.']))
            self.assertEqual(self.run_video(claude), 'preveden')
        self.assertIn('DAN1', claude.glossary_calls[1])       # ranija odluka je prosleđena
        self.assertIn('DAN1', claude.calls[1][1])             # i ima prednost nad novom
        self.assertNotIn('DAN2', claude.calls[1][1])
        (tr.GLOSSARY_DIR / 'serija.json').write_text('pokvareno')
        self.video.with_name('Serija.S01E02.sr.ai.srt').unlink()
        self.assertEqual(self.run_video(claude), 'preveden')

    def test_glossary_failure_does_not_stop_translation(self):
        self.english([f'Line {i}' for i in range(tr.CHUNK + 5)])
        real = tr.ask_claude

        def ask(prompt, lang='en', system=tr.SYSTEM, schema=tr.SCHEMA):
            if schema is tr.GLOSSARY_SCHEMA:
                raise tr.TranslationError('x', fatal=fatal)
            return real(prompt, lang, system, schema)
        with patch('translate.ask_claude', side_effect=ask):
            fatal = True
            with self.assertRaises(tr.TranslationError):
                self.run_video()
            fatal = False
            self.assertEqual(self.run_video(), 'preveden')

    def test_embedded_sources(self):
        streams = [dict(index=2, codec_name='subrip', tags={'language': 'fre'}, disposition={'forced': 1}),
                   dict(index=3, codec_name='hdmv_pgs_subtitle', tags={'language': 'eng'}),
                   dict(index=4, codec_name='subrip', tags={'language': 'fre'}),
                   dict(index=5, codec_name='ass', tags={'language': 'rus'}),
                   dict(index=6, codec_name='subrip', tags={'language': 'ger'})]
        with patch('translate.subprocess.run', return_value=SimpleNamespace(stdout=json.dumps({'streams': streams}))):
            self.assertEqual(tr.embedded_sources(self.video), {'fr': 4, 'ru': 5})

    def test_no_source(self):
        with patch('translate.embedded_sources', return_value={}):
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


class TestAudioLanguage(TestCase):
    def test_default_track_decides(self):
        def probe(*streams):
            return patch('translate.subprocess.run',
                         return_value=SimpleNamespace(stdout=json.dumps({'streams': list(streams)})))
        eng = dict(index=1, tags={'language': 'eng'}, disposition={'default': 0})
        fre = dict(index=2, tags={'language': 'fre'}, disposition={'default': 1})
        for streams, expected in (((eng, fre), 'fr'), ((eng,), 'en'), ((), None),
                                  ((dict(index=1, tags={'language': 'ger'}),), None), ((dict(index=1),), None)):
            with self.subTest(expected=expected), probe(*streams):
                self.assertEqual(tr.audio_language(Path('x.mkv')), expected)
