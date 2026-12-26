from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from tempfile import TemporaryDirectory
from pathlib import Path
from io import BytesIO
from urllib.parse import parse_qs
import titlovi as t

FAKE_ALASS = r"""#!/usr/bin/env python3
import os, re, sys
assert "--disable-fps-guessing" in sys.argv
video, inc, out = [a for a in sys.argv[1:] if not a.startswith("-")][:3]
if os.environ.get("FAKE_FAIL") == "1":
    sys.stderr.write("error: audio extraction failed\n")
    sys.exit(1)
shift = float(os.environ.get("FAKE_SHIFT", "0"))
if "--no-split" in sys.argv:
    shift = float(os.environ.get("FAKE_WHOLE", shift))
data = open(inc, encoding="utf-8").read()
def move(m):
    h, mi, s, ms = map(int, m.groups())
    t = max(0.0, h * 3600 + mi * 60 + s + ms / 1000 + shift)
    total = round(t * 1000)
    return "%02d:%02d:%02d,%03d" % (total // 3600000, total // 60000 % 60, total // 1000 % 60, total % 1000)
data = re.sub(r"(\d+):(\d\d):(\d\d),(\d{3})", move, data)
if os.environ.get("FAKE_DROP") == "1":
    data = data.split("\n\n", 1)[1]
open(out, "w", encoding="utf-8").write(data)
"""


class TestTitlovi(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'Serija.S02E04.1080p.MKV'
        self.path.write_bytes(bytes(131072))

    def test_episode(self):
        self.assertEqual(t.search_params(self.path), dict(query='serija', season_number=2,
                         episode_number=4, moviehash='0000000000020000'))

    def test_languages(self):
        for i, lang in enumerate(t.LANGS):
            api = Mock()
            def search(route):
                current = parse_qs(route.split('?')[1])['languages'][0]
                if current != lang:
                    return {'data': []}
                return {'data': [{'attributes': dict(language=lang, files=[dict(file_id=n)],
                        moviehash_match=n==1, download_count=n)} for n in [2,1]]}
            api.call.side_effect = search
            self.assertEqual(t.choose(api, self.path, t.LANGS), (lang, 1))
            self.assertEqual(api.call.call_count, 2*i+1)

    def test_no_match(self):
        api = Mock()
        api.call.return_value = {'data': []}
        self.assertIsNone(t.choose(api, self.path, t.LANGS))

    def test_save(self):
        api = Mock()
        api.call.return_value = {'link':'https://example.com/file'}
        target = self.path.with_suffix('.sr.srt')
        data = b'1\n00:00:01,000 --> 00:00:02,000\nTest'
        with patch('titlovi.urlopen', side_effect=[BytesIO(data), BytesIO(data+b'2')]):
            t.download(api, 1, target)
            with self.assertRaises(FileExistsError):
                t.download(api, 1, target)
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(t.existing_subtitle(self.path), target)

    def test_recursive_folder_and_names(self):
        root = self.path.parent / 'Filmovi'
        nested = root / 'A' / 'B'
        nested.mkdir(parents=True)
        videos = [root / 'Most.mp4', root / 'Drugi film.avi',
                  root / 'A' / 'Most.mkv', nested / 'Serija.S01E02.MKV']
        for video in videos:
            with video.open('wb') as stream:
                stream.truncate(100_000_000)
        (nested / 'opis.txt').touch()
        expected = {root / 'Most.hr.srt', root / 'Drugi film.hr.srt',
                    root / 'A' / 'Most.hr.srt', nested / 'Serija.S01E02.hr.srt'}
        data = b'1\n00:00:01,000 --> 00:00:02,000\nTest'
        def call(route, body=None):
            if route == 'download':
                return {'link': 'https://example.com/file'}
            return {'data': [{'attributes': {'language': 'hr', 'files': [{'file_id': 1}]}}]}
        with patch('sys.argv', ['titlovi', str(root)]), patch('titlovi.API') as api, \
                patch('titlovi.urlopen', side_effect=lambda *a, **kw: BytesIO(data)):
            api.return_value.call.side_effect = call
            self.assertEqual(t.main(), 0)
        self.assertEqual(set(root.rglob('*.srt')), expected)
        self.assertTrue(all(path.read_bytes() == data for path in expected))

    def test_exclusions_before_login(self):
        root = self.path.parent
        nested = root / 'Film'
        nested.mkdir()
        for name, size in [('Film.mp4', 99_999_999), ('sample.mkv', 100_000_000),
                           ('SAMPLE.1080p.MP4', 150_000_000)]:
            with (nested / name).open('wb') as stream:
                stream.truncate(size)
        with patch('sys.argv', ['titlovi', str(root)]), patch('titlovi.API') as api:
            self.assertEqual(t.main(), 0)
            api.assert_not_called()

    def test_sequel_title_retry(self):
        movie = self.path.rename(self.path.parent / 'Senka.2.2015.HDRip.XViD-GRUPA.avi')
        api = Mock()
        api.call.side_effect = [{'data': []}, {'data': [{'attributes': {
            'language': 'hr', 'files': [{'file_id': 42}], 'feature_details': {'year': 2015}
        }}]}]
        self.assertEqual(t.choose(api, movie, t.LANGS), ('hr', 42))
        self.assertIn('moviehash=', api.call.call_args_list[0].args[0])
        api.call.assert_called_with('subtitles?languages=hr&query=senka+2&year=2015')

    def test_existing_subtitle_skips_login(self):
        folder = self.path.parent
        movie = folder / 'Most.mp4'
        with movie.open('wb') as stream:
            stream.truncate(t.MIN_VIDEO_BYTES)
        for other in ('Most.2.hr.srt', 'Mostar.srt', 'Drugi.en.srt'):
            (folder / other).touch()
        self.assertIsNone(t.existing_subtitle(movie))
        for name in ('Most.srt', 'Most.en.srt', 'MOST.SR.SRT', 'Most.de.forced.ass', 'Most.bs.vtt'):
            with self.subTest(name=name), patch('sys.argv', ['titlovi', str(folder)]), patch('titlovi.API') as api:
                sub = folder / name
                sub.touch()
                self.assertEqual(t.main(), 0)
                api.assert_not_called()
                sub.unlink()

    def test_remember_password(self):
        home = self.path.parent
        config = home / '.config/titlovi/config.json'
        config.parent.mkdir(parents=True)
        config.write_text('{"username":"test","api_key":"demo"}')
        with patch.object(t.Path, 'home', return_value=home), patch.dict(t.os.environ, {}, clear=True), \
                patch('titlovi.secret', return_value='demo-pass') as prompt, \
                patch.object(t.API, 'call', return_value={'token':'demo'}) as login:
            t.API()
            t.API()
            prompt.assert_called_once()
            login.assert_called_with('login', {'username':'test', 'password':'demo-pass'})
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            self.assertEqual(t.json.loads(config.read_text())['api_key'], 'demo')

    def test_download_headers_and_errors(self):
        target = self.path.with_suffix('.srt')
        api = Mock()
        api.call.return_value = {'link': 'https://example.com/private'}
        def forbidden():
            return t.HTTPError('https://example.com/private', 403, 'Forbidden', {},
                               BytesIO(b'{"message":"Access denied"}'))
        with patch('titlovi.urlopen', side_effect=forbidden()) as fetch:
            with self.assertRaises(t.HTTPError) as err:
                t.download(api, 1, target)
            self.assertEqual(fetch.call_args.args[0].header_items(), [('User-agent', t.USER_AGENT)])
            self.assertIn('(GET) — HTTP 403 Access denied', t.http_message(err.exception))
        api.call.side_effect = forbidden()
        with self.assertRaises(t.HTTPError) as err:
            t.download(api, 1, target)
        self.assertIn('POST /download', t.http_message(err.exception))
        self.assertFalse(target.exists())

    def test_retry(self):
        def limit(headers):
            return t.HTTPError('https://example.com', 429, 'limit', headers, BytesIO())
        with patch('titlovi.time.sleep') as sleep, patch('titlovi.urlopen', side_effect=[
                limit({'Retry-After':'9'}), 'ok']):
            self.assertEqual(t.open_with_retry('url', 30), 'ok')
            sleep.assert_called_once_with(9)
        with patch('titlovi.time.sleep') as sleep, patch('titlovi.urlopen', side_effect=[
                limit({}) for _ in range(4)]):
            with self.assertRaises(t.HTTPError) as err:
                t.open_with_retry('url', 30)
            err.exception.close()
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [5,10,20])

    def test_daily_limit_message(self):
        err = t.HTTPError('url', 406, 'quota', {}, BytesIO(
            b'{"remaining":-1,"reset_time_utc":"2026-12-13T23:59:59.000Z"}'))
        message = t.http_message(err)
        self.assertIn('Preostalo preuzimanja: 0', message)
        self.assertIn('Obnova kvote:', message)

    def test_last_download(self):
        from io import StringIO
        root = self.path.parent
        (root / 'B').mkdir()
        for file in ['A.mp4','B/B.mp4','B/C.mp4','B/D.mp4']:
            with (root / file).open('wb') as stream:
                stream.truncate(t.MIN_VIDEO_BYTES)
        (root / 'B/D.en.srt').touch()
        with patch('sys.argv', ['titlovi', str(root)]), patch('titlovi.API') as api, \
                patch('titlovi.choose', return_value=('hr', 123)) as choose, \
                patch('sys.stdout', new_callable=StringIO) as output, \
                patch('titlovi.urlopen', return_value=BytesIO(b'00:00:01,000 --> 00:00:02,000')):
            api.return_value.call.return_value = {'remaining':0,'link':'https://example.com/file',
                                                   'reset_time':'01:30:00'}
            self.assertEqual(t.main(), 1)
            choose.assert_called_once()
            self.assertTrue((root / 'A.hr.srt').exists())
            self.assertIn('Do obnove kvote: 01:30:00', output.getvalue())
            self.assertIn('Bez titla: 2, od toga neobrađeno: 2', output.getvalue())

    def test_godina_10_rejects_episode_and_other_film(self):
        movie = self.path.rename(self.path.parent / 'Godina 10 - Prevedeni Naslov (2024) 1080p.mkv')
        (movie.parent / 'movie.nfo').write_text('<movie><title>Godina 10</title><year>2024</year><imdbid>tt0000777</imdbid></movie>')
        api = Mock()
        def row(i, kind, imdb):
            return {'attributes': dict(language='en', moviehash_match=True, download_count=i,
                files=[dict(file_id=i)], feature_details=dict(feature_type=kind, imdb_id=imdb, year=2024))}
        api.call.return_value = {'data': [row(90,'Episode',12345), row(88,'Movie',12345), row(1,'Movie',777)]}
        self.assertEqual(t.choose(api, movie, ['en']), ('en',1))
        self.assertIn('imdb_id=777',api.call.call_args.args[0])

    def test_episode_rejects_other_series(self):
        api = Mock()
        def row(i, parent, exact=False):
            return {'attributes': dict(language='hr', moviehash_match=exact, download_count=i,
                files=[dict(file_id=i)], feature_details=dict(
                    feature_type='Episode', parent_title=parent, season_number=2, episode_number=4))}
        api.call.return_value = {'data': [row(90, 'Druga Serija'), row(5, 'Serija (2019)')]}
        self.assertEqual(t.choose(api, self.path, ['hr']), ('hr', 5))
        api.call.return_value = {'data': [row(90, 'Druga Serija')]}
        self.assertIsNone(t.choose(api, self.path, ['hr']))
        api.call.return_value = {'data': [row(3, 'Druga Serija', exact=True)]}
        self.assertEqual(t.choose(api, self.path, ['hr']), ('hr', 3))

    def test_last_year_in_title(self):
        movie = self.path.rename(self.path.parent / 'Grad.2049.2017.1080p.mkv')
        params = t.search_params(movie)
        self.assertEqual((params['query'], params['year']), ('grad 2049', '2017'))
        movie = movie.rename(movie.parent / '1917.2019.mkv')
        params = t.search_params(movie)
        self.assertEqual((params['query'], params['year']), ('1917', '2019'))

    def movie_rows(self, *rows):
        return {'data': [{'attributes': dict(
            language=lang, files=[dict(file_id=i)], moviehash_match=False, download_count=dl, fps=fps,
            release=release, feature_details=dict(feature_type='Movie', title='Pod', year=2022))}
            for lang, i, dl, fps, release in rows]}

    def test_fps_and_release_ranking(self):
        movie = self.path.rename(self.path.parent / 'Pod.2022.720p.WEBRip.800MB.x264-GRUPA.mkv')
        api = Mock()
        with patch('titlovi.video_info', return_value=(25.0, 5865.0)):
            api.call.return_value = self.movie_rows(('hr', 1, 900, 23.976, 'Pod.2022.BluRay'),
                                                    ('hr', 2, 10, 25.0, 'Pod.2022.WEB'),
                                                    ('hr', 3, 50, 0, 'Pod.2022.BluRay'))
            self.assertEqual(t.choose(api, movie, ['hr']), ('hr', 2))
            self.assertEqual(api.chosen_fps, 25.0)
            api.call.return_value = self.movie_rows(('hr', 1, 900, 23.976, 'Pod.2022.BluRay'),
                                                    ('hr', 3, 50, 0, 'Pod.2022.BluRay'),
                                                    ('hr', 4, 5, 0, 'Pod.2022.720p.WEBRip.x264-GRUPA'))
            self.assertEqual(t.choose(api, movie, ['hr']), ('hr', 4))
            self.assertIsNone(api.chosen_fps)
            api.call.return_value = self.movie_rows(('hr', 1, 900, 23.976, 'Pod.2022.BluRay'))
            self.assertEqual(t.choose(api, movie, ['hr']), ('hr', 1))
            self.assertEqual(api.chosen_fps, 23.976)

    def test_unfixable_fps_goes_to_next_language(self):
        movie = self.path.rename(self.path.parent / 'Pod.2022.mkv')
        api = Mock()
        def search(route):
            lang = parse_qs(route.split('?')[1])['languages'][0]
            return self.movie_rows(('hr', 1, 900, 29.97, 'x')) if lang == 'hr' else self.movie_rows(('sr', 2, 1, 25.0, 'x'))
        api.call.side_effect = search
        with patch('titlovi.video_info', return_value=(25.0, 5865.0)):
            self.assertEqual(t.choose(api, movie, ['hr', 'sr']), ('sr', 2))

    def test_timing_factor(self):
        self.assertAlmostEqual(t.timing_factor(6114, 25.0, 5865), 23.976 / 25)
        self.assertIsNone(t.timing_factor(5800, 25.0, 5865))
        self.assertAlmostEqual(t.timing_factor(5600, 25.0, 5865, 23.976), 23.976 / 25)
        self.assertAlmostEqual(t.timing_factor(5600, 23.976, 6116, 25), 25 / 23.976)
        self.assertIsNone(t.timing_factor(5600, 25.0, 5865, 25))
        self.assertIsNone(t.timing_factor(5600, 25.0, 5865, 29.97))
        self.assertIsNone(t.timing_factor(7000, 23.976, 5865))

    def test_fit_timing(self):
        target = self.path.with_name('film.hr.srt')
        target.write_bytes('1\r\n00:00:54,180 --> 00:00:58,059\r\nĐ\r\n\r\n2\r\n01:41:49,193 --> 01:41:54,198\r\nkraj\r\n'.encode('cp1250'))
        with patch('titlovi.video_info', return_value=(25.0, 5865.4)):
            self.assertTrue(t.fit_timing(self.path, target, None, backup=True))
            self.assertFalse(t.fit_timing(self.path, target, None))
        self.assertEqual(target.read_bytes(),
                         '1\r\n00:00:51,961 --> 00:00:55,681\r\nĐ\r\n\r\n2\r\n01:37:38,960 --> 01:37:43,760\r\nkraj\r\n'.encode('cp1250'))
        self.assertTrue(self.path.with_name('Serija.S02E04.1080p.zh.srt').exists())
        self.assertFalse(self.path.with_name('Serija.S02E04.1080p.zh.1.srt').exists())
        with patch('titlovi.video_info', return_value=(None, None)):
            self.assertFalse(t.fit_timing(self.path, target, 23.976))

    def test_credit_cues_ignored(self):
        def srt(*cues):
            return b''.join(b'%d\r\n%s\r\n%s\r\n\r\n' % (i, times.encode(), text.encode())
                            for i, (times, text) in enumerate(cues, 1))
        dialogue = ('01:35:00,000 --> 01:35:02,000', 'Zbogom.')
        for credit in ('Titlove napravio OPEN SUBTITLES korisnik Miloje', 'Preveo: Miloje',
                       'Sync & corrections by Miloje', 'www.titlovi.com', 'Превео Милоје',
                       'Advertise your product or brand here'):
            data = srt(dialogue, ('01:39:00,000 --> 01:39:04,000', credit))
            self.assertEqual(t.last_dialogue(data), 5702, credit)
            target = self.path.with_name('film.sr.srt')
            target.write_bytes(data)
            with patch('titlovi.video_info', return_value=(25.0, 5865.0)):
                self.assertFalse(t.fit_timing(self.path, target))
            self.assertEqual(target.read_bytes(), data)
        self.assertEqual(t.last_dialogue(srt(dialogue, ('01:39:00,000 --> 01:39:04,000', 'Sad otvori oči.'))), 5944)
        self.assertIsNone(t.last_dialogue(srt(('00:00:01,000 --> 00:00:02,000', 'opensubtitles.org'))))

    def test_quality_filters_and_preferences(self):
        movie = self.path.rename(self.path.parent / 'Pod.2022.mkv')
        api = Mock()
        def rows(*items):
            return {'data': [{'attributes': dict(language='hr', files=[dict(file_id=i)], download_count=dl,
                    feature_details=dict(feature_type='Movie', title='Pod', year=2022), **extra)}
                    for i, dl, extra in items]}
        with patch('titlovi.video_info', return_value=(None, None)):
            api.call.return_value = rows((1, 900, dict(foreign_parts_only=True)), (2, 800, dict(machine_translated=True)),
                                         (3, 700, dict(ai_translated=True)), (4, 5, {}))
            self.assertEqual(t.choose(api, movie, ['hr']), ('hr', 4))
            api.call.return_value = rows((1, 900, dict(hearing_impaired=True)), (2, 5, dict(hearing_impaired=False)))
            self.assertEqual(t.choose(api, movie, ['hr']), ('hr', 2))
            api.call.return_value = rows((1, 900, {}), (2, 5, dict(from_trusted=True)))
            self.assertEqual(t.choose(api, movie, ['hr']), ('hr', 2))
            api.call.return_value = rows((1, 900, dict(foreign_parts_only=True)))
            self.assertIsNone(t.choose(api, movie, ['hr']))

    def test_any_language_takes_most_downloaded(self):
        movie = self.path.rename(self.path.parent / 'Pod.2022.mkv')
        api = Mock()
        def row(file_id, language, downloads, **extra):
            return {'attributes': dict(language=language, files=[dict(file_id=file_id)], download_count=downloads,
                    feature_details=dict(feature_type='Movie', title='Pod', year=2022), **extra)}
        api.call.return_value = {'data': [row(1, 'de', 50, from_trusted=True), row(2, 'pt-BR', 900),
                                          row(3, 'pl', 5000, ai_translated=True)]}
        with patch('titlovi.video_info', return_value=(None, None)):
            self.assertEqual(t.choose(api, movie, [t.ANY_LANGUAGE]), ('pt-BR', 2))
        route = api.call.call_args.args[0]
        self.assertIn('order_by=download_count', route)
        self.assertNotIn('languages=', route)

    def test_series_imdb_id_from_nfo(self):
        episode = self.path.rename(self.path.parent / "L'Effondrement S01E04.mkv")
        nfo = episode.parent / 'tvshow.nfo'
        nfo.write_text("<tvshow><title>L'Effondrement</title><imdb_id>tt11248266</imdb_id></tvshow>")
        self.assertEqual(t.search_params(episode)['parent_imdb_id'], '11248266')
        api = Mock()
        def item(parent_id):
            return {'data': [{'attributes': dict(language='fr', files=[dict(file_id=4)], feature_details=dict(
                feature_type='Episode', parent_title='The Collapse', parent_imdb_id=parent_id,
                season_number=1, episode_number=4))}]}
        with patch('titlovi.video_info', return_value=(None, None)):
            api.call.return_value = item(11248266)
            self.assertEqual(t.choose(api, episode, ['fr']), ('fr', 4))
            self.assertIn('parent_imdb_id=11248266', api.call.call_args.args[0])
            self.assertNotIn('query=', api.call.call_args.args[0])
            api.call.return_value = item(999)  # druga serija; na kraju se proba i po nazivu
            self.assertIsNone(t.choose(api, episode, ['fr']))
            self.assertIn('query=', api.call.call_args.args[0])
        nfo.write_text('<tvshow><title>Druga serija</title><imdb_id>tt11248266</imdb_id></tvshow>')
        self.assertNotIn('parent_imdb_id', t.search_params(episode))

    def test_embedded_subtitles(self):
        import json, subprocess
        def ffprobe(streams):
            return subprocess.CompletedProcess([], 0, json.dumps({'streams': streams, 'format': {'duration': '60'}}).encode())
        video = {'codec_type': 'video', 'avg_frame_rate': '24000/1001'}
        cases = [([{'codec_type': 'subtitle', 'tags': {'language': 'hrv'}}], ((), 'hr')),
                 ([{'codec_type': 'subtitle', 'tags': {'language': 'eng'}}], (('hr', 'sr', 'bs'), 'en')),
                 ([{'codec_type': 'subtitle', 'tags': {'language': 'srp'}, 'disposition': {'forced': 1}}],
                  (t.LANGS, None)),
                 ([{'codec_type': 'subtitle', 'tags': {'language': 'ger'}}], (t.LANGS, None))]
        for i, (streams, expected) in enumerate(cases):
            self.path.write_bytes(bytes(131072 + i))
            with patch('titlovi.subprocess.run', return_value=ffprobe([video] + streams)):
                self.assertEqual(t.search_languages(self.path), expected)
                self.assertEqual(t.video_info(self.path), (23.976, 60.0))
        with patch('titlovi.subprocess.run', side_effect=OSError):
            self.path.write_bytes(bytes(140000))
            self.assertEqual(t.search_languages(self.path), (t.LANGS, None))

    def test_cli_embedded_subtitle(self):
        root = self.path.parent
        with (root / 'Film.mkv').open('wb') as stream:
            stream.truncate(t.MIN_VIDEO_BYTES)
        with patch('sys.argv', ['titlovi', str(root)]), patch('titlovi.API') as api, \
                patch('titlovi.search_languages', return_value=((), 'hr')):
            self.assertEqual(t.main(), 0)
            api.assert_not_called()
        with patch('sys.argv', ['titlovi', str(root)]), patch('titlovi.API'), \
                patch('titlovi.search_languages', return_value=(('hr', 'sr', 'bs'), 'en')), \
                patch('titlovi.choose', return_value=None) as choose:
            self.assertEqual(t.main(), 0)
            choose.assert_called_once()
            self.assertEqual(choose.call_args.args[2], ('hr', 'sr', 'bs'))
        self.assertFalse((root / t.MARK).exists())

    def test_to_utf8(self):
        latin = '1\r\n00:00:01,000 --> 00:00:02,000\r\nČuješ li ćuk, đače? Šta žele?\r\n'
        cyrillic = '1\r\n00:00:01,000 --> 00:00:02,000\r\nЧујеш ли, ђаче? Шта желе?\r\n'
        self.assertEqual(t.to_utf8(latin.encode()), (latin.encode(), None))
        self.assertEqual(t.to_utf8(latin.encode('cp1250')), (latin.encode(), 'CP1250'))
        self.assertEqual(t.to_utf8(cyrillic.encode('cp1251')), (cyrillic.encode(), 'CP1251'))
        for lang, text in (('es', '¿Señor? Mañana'), ('fr', 'Où est le garçon, œuvre'), ('it', 'Perché è così')):
            self.assertEqual(t.to_utf8(text.encode('cp1252'), lang), (text.encode(), 'CP1252'))
        self.assertEqual(t.to_utf8(b'\xff\xfe' + latin.encode('utf-16-le')), (latin.encode(), 'UTF-16-LE'))
        api = Mock()
        api.call.return_value = {'link': 'https://example.com/file'}
        target = self.path.with_name('film.hr.srt')
        with patch('titlovi.urlopen', return_value=BytesIO(latin.encode('cp1250'))):
            t.download(api, 1, target)
        self.assertEqual(target.read_bytes(), latin.encode())

    def test_log_filter_and_rotation(self):
        home = self.path.parent
        log = home / '.titlovi-cli.log'
        with patch.object(t.Path, 'home', return_value=home), patch.object(t, '_source', 'TEST'), \
                patch('builtins.print'):
            t.report('Nov fajl; pretraga za ~5 min')
            t.report('Downloads: obrisan', 'x.jpg')
            t.report('Titl usklađen sa videom (23.976 → 25 fps)')
            self.assertEqual(len(log.read_text().splitlines()), 2)
            with patch.object(t, 'LOG_LIMIT', 10):
                t.report('Sačuvan: y.srt')
        self.assertIn('Sačuvan', log.read_text())
        self.assertEqual(len(log.read_text().splitlines()), 1)
        self.assertEqual(len((home / '.titlovi-cli.log.1').read_text().splitlines()), 2)

    def test_token_cache(self):
        home = self.path.parent
        config = home / '.config/titlovi/config.json'
        config.parent.mkdir(parents=True)
        config.write_text('{"username":"test","api_key":"demo","password":"pass"}')
        expired = t.HTTPError('url', 401, 'Unauthorized', {}, BytesIO(b'{}'))
        with patch.object(t.Path, 'home', return_value=home), patch.dict(t.os.environ, {}, clear=True), \
                patch('builtins.print'), patch('titlovi.time.sleep'), \
                patch.object(t.API, 'request', return_value={'token': 'one'}) as request:
            t.API()
            api = t.API()
            self.assertEqual(request.call_count, 1)
            self.assertEqual(api.headers['Authorization'], 'Bearer one')
            token = home / '.local/state/titlovi/token.json'
            self.assertEqual(token.stat().st_mode & 0o777, 0o600)
            self.assertNotIn('pass', token.read_text())
            request.side_effect = [expired, {'token': 'two'}, {'data': []}]
            self.assertEqual(api.call('subtitles?x=1'), {'data': []})
            self.assertEqual(api.headers['Authorization'], 'Bearer two')
            request.side_effect = None
            with patch.object(t.time, 'time', return_value=t.time.time() + 86400):
                t.API()
            self.assertEqual(request.call_args.args[0], 'login')
            config.write_text('{"username":"drugi","api_key":"demo","password":"pass"}')
            request.reset_mock()
            t.API()
            request.assert_called_once()

    def fake_alass(self, shift=2.0, drop=False, fail=False):
        """Lažni alass: pomera sve replike za `shift` sekundi (ili izbacuje repliku / pada)."""
        script = self.path.parent / 'alass'
        script.write_text(FAKE_ALASS)
        script.chmod(0o755)
        self.enterContext(patch.dict(t.os.environ, FAKE_SHIFT=str(shift), FAKE_DROP=str(int(drop)),
                                     FAKE_FAIL=str(int(fail))))
        return str(script)

    def srt_file(self, cues=30):
        target = self.path.with_name('film.hr.srt')
        target.write_text(''.join(f'{i}\n00:{i:02d}:00,000 --> 00:{i:02d}:02,000\nReplika {i}\n\n'
                                  for i in range(1, cues + 1)), encoding='utf-8')
        return target

    def test_sync_audio(self):
        target = self.srt_file()
        with patch('titlovi.video_info', return_value=(23.976, 3600.0)), patch('builtins.print'):
            with patch('titlovi.alass_path', return_value=None):
                self.assertFalse(t.sync_audio(self.path, target))
            with patch('titlovi.alass_path', return_value=self.fake_alass(2.0)):
                self.assertTrue(t.sync_audio(self.path, target, backup=True))
            self.assertIn(b'00:01:02,000 --> 00:01:04,000', target.read_bytes())
            self.assertFalse(self.path.with_name('Serija.S02E04.1080p.zh.srt').exists())  # 2 s: bez kopije
            with patch('titlovi.alass_path', return_value=self.fake_alass(2.5)):
                self.assertTrue(t.sync_audio(self.path, target, backup=True))
            self.assertIn(b'00:01:02,000 --> 00:01:04,000', self.path.with_name('Serija.S02E04.1080p.zh.srt').read_bytes())
            with patch('titlovi.alass_path', return_value=self.fake_alass(0.0)):
                self.assertFalse(t.sync_audio(self.path, target))
            for kwargs in (dict(shift=900.0), dict(drop=True), dict(fail=True), dict(shift=-3600.0)):
                before = target.read_bytes()
                with self.subTest(**kwargs), patch('titlovi.alass_path', return_value=self.fake_alass(**kwargs)):
                    self.assertFalse(t.sync_audio(self.path, target))
                    self.assertEqual(target.read_bytes(), before)
            with patch('titlovi.video_info', return_value=(23.976, 1810.0)), \
                    patch('titlovi.alass_path', return_value=self.fake_alass(30.0)):
                self.assertFalse(t.sync_audio(self.path, target))
            short = self.srt_file(cues=5)
            with patch('titlovi.alass_path', return_value=self.fake_alass(2.0)) as tool:
                self.assertFalse(t.sync_audio(self.path, short))

    def test_sync_falls_back_to_whole_shift(self):
        target = self.srt_file()
        with patch('titlovi.video_info', return_value=(23.976, 3600.0)), patch('builtins.print'), \
                patch('titlovi.alass_path', return_value=self.fake_alass(900.0)):
            before = target.read_bytes()
            for whole in ('117', '-11'):
                with patch.dict(t.os.environ, FAKE_WHOLE=whole):
                    self.assertFalse(t.sync_audio(self.path, target))
                    self.assertEqual(target.read_bytes(), before)
            measured = []
            with patch.dict(t.os.environ, FAKE_WHOLE='4'):
                self.assertTrue(t.sync_audio(self.path, target, measured=measured))
            self.assertIn(b'00:01:04,000 --> 00:01:06,000', target.read_bytes())
            self.assertEqual(measured, [])

    def test_replace_ai(self):
        folder = self.path.parent
        ai = folder / (self.path.stem + '.sr.ai.srt')
        self.assertIsNone(t.ai_subtitle(self.path))
        ai.write_text('ai')
        self.assertEqual(t.ai_subtitle(self.path), ai)
        (folder / (self.path.stem + '.en.srt')).write_text('en')
        self.assertEqual(t.ai_subtitle(self.path), ai)
        api = Mock(chosen_exact=False)
        with patch('titlovi.choose', return_value=None), patch('builtins.print'):
            self.assertIsNone(t.replace_ai(api, self.path))
        with patch('titlovi.choose', return_value=('hr', 5)), patch('titlovi.repair'), patch('builtins.print'):
            with patch('titlovi.download', side_effect=ValueError), self.assertRaises(ValueError):
                t.replace_ai(api, self.path)
            self.assertTrue(ai.exists())
            with patch('titlovi.download', side_effect=lambda a, i, target: target.write_text('pravi')):
                target = t.replace_ai(api, self.path)
        self.assertEqual(target.read_text(), 'pravi')
        self.assertFalse(ai.exists())
        self.assertEqual((folder / (ai.name + '.bak')).read_text(), 'ai')
        ai.write_text('ai')
        self.assertIsNone(t.ai_subtitle(self.path))  # pravi titl već postoji

    def test_sync_verdict_rejects_fragments(self):
        old = [(100.0 * i, 100.0 * i + 2) for i in range(1, 61)]
        blocks = lambda size: [(a + (i // size) % 2 * 3, b + (i // size) % 2 * 3) for i, (a, b) in enumerate(old)]
        self.assertIsNotNone(t.sync_verdict(old, blocks(10), 7200))  # 5 prelaza
        self.assertIsNone(t.sync_verdict(old, blocks(5), 7200))      # 11 prelaza

    def test_sync_verdict_rejects_uneven_shift(self):
        old = [(100.0 * i, 100.0 * i + 2) for i in range(1, 61)]
        tail = lambda first, rest: [(a + (first if i < 30 else rest), b + (first if i < 30 else rest))
                                    for i, (a, b) in enumerate(old)]
        self.assertIsNotNone(t.sync_verdict(old, tail(40, 40), 7200))   # ceo titl kasni
        self.assertIsNotNone(t.sync_verdict(old, tail(-1, 8), 7200))
        self.assertIsNone(t.sync_verdict(old, tail(0, 44.9), 7200))
        self.assertIsNone(t.sync_verdict(old, tail(-6, 6), 7200))

    def test_describe_shifts(self):
        old = [(100.0 * i, 100.0 * i + 2) for i in range(1, 61)]
        moved = lambda f: [(f(a, i), f(b, i)) for i, (a, b) in enumerate(old)]
        self.assertEqual(t.describe_shifts(old, moved(lambda x, i: x + 2)), 'pomeraj +2.0 s')
        self.assertEqual(t.describe_shifts(old, moved(lambda x, i: x + (1 if i < 30 else 4))),
                         'pomeraj +4.0 s (od +1.0 do +4.0 s, 1 prelaz)')
        self.assertEqual(t.describe_shifts(old, moved(lambda x, i: x * 23.976 / 25)),
                         'promena brzine ×0.9590, kraj pomeren -245.8 s')

    def test_friendly_rename(self):
        folder = self.path.parent / 'Ulica (2024)'
        folder.mkdir()
        video = folder / 'Ulica.2024.720p.WEBRip.800MB.x264-GRUPA.mkv'
        for name in (video.name, video.stem + '.sr.srt', video.stem + '.zh.srt', video.stem + '.nfo', 'movie.nfo'):
            (folder / name).write_text(name)
        with patch('builtins.print'):
            renamed = t.friendly_rename(video)
        self.assertEqual(renamed, folder / 'Ulica (2024).mkv')
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         ['Ulica (2024).mkv', 'Ulica (2024).nfo', 'Ulica (2024).sr.srt',
                          'Ulica (2024).zh.srt', 'movie.nfo'])
        self.assertEqual((folder / 'Ulica (2024).sr.srt').read_text(), video.stem + '.sr.srt')
        self.assertEqual(t.friendly_rename(renamed), renamed)
        other = folder / 'Ulica.2024.1080p.mkv'
        other.write_text('x')
        with patch('builtins.print'):
            self.assertEqual(t.friendly_rename(other), other)  # ime je zauzeto
        episode = folder / 'Serija.2020.S01E02.mkv'
        episode.write_text('x')
        self.assertEqual(t.friendly_rename(episode), episode)

    def test_rename_target_prefers_folder_name(self):
        for folder, name, expected in (
                ('Dobro, Lose, Zlo (2026)', 'Dobro.Lose.Zlo.2026.1080p.mkv',
                 'Dobro, Lose, Zlo (2026)'),
                ('Kuca (1985)', '01 Kuca - Komedija 1985 Eng Subs 1080p [H264-mp4].mp4', 'Kuca (1985)'),
                ('Pogresna godina (1999)', 'Film.2001.720p.mkv', 'Film (2001)'),
                ('Downloads', 'Film.2001.720p.mkv', 'Film (2001)'),
                ('Serija (2020)', 'Serija.S01E02.mkv', None)):
            with self.subTest(folder=folder):
                self.assertEqual(t.rename_target(Path(folder) / name), expected)

    def test_finish_renames_only_exact_and_verified(self):
        folder = self.path.parent / 'Film'
        folder.mkdir()
        video = folder / 'Some.Movie.2019.1080p.BluRay.x264.mkv'
        video.write_text('v')
        target = folder / (video.stem + '.hr.srt')
        target.write_text('t')
        api = SimpleNamespace(chosen_exact=False)
        with patch('titlovi.repair', return_value=True), patch('builtins.print'):
            self.assertEqual(t.finish(api, video, target, None), target)
            api.chosen_exact = True
            with patch('titlovi.repair', return_value=False):
                self.assertEqual(t.finish(api, video, target, None), target)
            self.assertEqual(t.finish(api, video, target, None), folder / 'Some Movie (2019).hr.srt')
        self.assertTrue((folder / 'Some Movie (2019).mkv').exists())

    def test_repair_reports_perfect_match(self):
        target = self.srt_file()
        with patch('titlovi.video_info', return_value=(23.976, 3600.0)), patch('builtins.print'), \
                patch('titlovi.setting', return_value=True):
            for shift, perfect in ((0.0, True), (1.0, True), (1.5, False)):
                with self.subTest(shift=shift), patch('titlovi.alass_path', return_value=self.fake_alass(shift)):
                    self.assertEqual(t.repair(self.path, target), perfect)
            with patch('titlovi.alass_path', return_value=None):
                self.assertFalse(t.repair(self.path, target))

    def test_cli_fix_naming(self):
        root = self.path.parent / 'Biblioteka'
        (root / 'A').mkdir(parents=True)
        (root / 'B').mkdir()
        videos = [root / 'A' / 'The.Movie.2001.1080p.BluRay.x264.mkv', root / 'B' / 'Bez.Titla.2010.720p.mkv',
                  root / 'A' / 'Serija.S01E02.1080p.mkv']
        for video in videos:
            with video.open('wb') as stream:
                stream.truncate(t.MIN_VIDEO_BYTES)
        (root / 'A' / 'The.Movie.2001.1080p.BluRay.x264.hr.srt').write_text('t')
        (root / 'A' / 'Serija.S01E02.1080p.hr.srt').write_text('t')
        with patch('sys.argv', ['titlovi', str(root), '--fix-naming', '--dry-run']), patch('builtins.print'):
            self.assertEqual(t.main(), 0)
        self.assertTrue(videos[0].exists())
        with patch('sys.argv', ['titlovi', str(root), '--fix-naming']), patch('titlovi.API') as api, \
                patch('builtins.print'):
            self.assertEqual(t.main(), 0)
            api.assert_not_called()
        self.assertEqual(sorted(p.name for p in (root / 'A').iterdir()),
                         ['Serija.S01E02.1080p.hr.srt', 'Serija.S01E02.1080p.mkv',
                          'The Movie (2001).hr.srt', 'The Movie (2001).mkv'])
        self.assertTrue(videos[1].exists())
        with patch('sys.argv', ['titlovi', str(root), '--fix-naming', '--sync']), \
                patch('sys.stderr'), self.assertRaises(SystemExit):
            t.main()

    def test_fix_naming_renames_folder(self):
        root = self.path.parent / 'Biblioteka'
        single = root / 'Film (2018) [WEBRip] [720p] [GRUPA]'
        double = root / 'Dva Filma 2018'
        noyear = root / 'Razno'
        for folder, names in ((single, ['Film.2018.720p.WEBRip.x264-GRUPA.mp4']),
                              (double, ['Prvi.2018.mkv', 'Drugi.2018.mkv']),
                              (noyear, ['Treci.2018.mkv'])):
            folder.mkdir(parents=True)
            for name in names:
                with (folder / name).open('wb') as stream:
                    stream.truncate(t.MIN_VIDEO_BYTES)
                (folder / name).with_suffix('.hr.srt').write_text('t')
        (single / 'Subs').mkdir()
        with patch('sys.argv', ['titlovi', '--fix-naming', '--dry-run', str(root)]), patch('builtins.print'):
            self.assertEqual(t.main(), 0)
        self.assertTrue(single.exists())
        with patch('sys.argv', ['titlovi', '--fix-naming', str(root)]), patch('builtins.print'):
            self.assertEqual(t.main(), 0)
        self.assertEqual(sorted(p.name for p in root.iterdir()), ['Dva Filma 2018', 'Film (2018)', 'Razno'])
        self.assertEqual(sorted(p.name for p in (root / 'Film (2018)').iterdir()),
                         ['Film (2018).hr.srt', 'Film (2018).mp4', 'Subs'])
        protected = root / 'Zasticen 2001'
        protected.mkdir()
        video = protected / 'Zasticen.2001.mkv'
        video.write_text('v')
        with patch('titlovi.protected_folders', return_value={protected.resolve()}):
            self.assertIsNone(t.folder_rename_target(video))
        self.assertEqual(t.folder_rename_target(video), 'Zasticen (2001)')

    def test_cli_sync_existing(self):
        root = self.path.parent / 'Filmovi'
        root.mkdir()
        video = root / 'Film.2020.mkv'
        with video.open('wb') as stream:
            stream.truncate(t.MIN_VIDEO_BYTES)
        for name in ('Film.2020.hr.srt', 'Film.2020.en.srt', 'Drugi.hr.srt'):
            (root / name).write_text(''.join(f'{i}\n00:{i:02d}:00,000 --> 00:{i:02d}:02,000\nX\n\n' for i in range(1, 31)))
        with patch('sys.argv', ['titlovi', str(root), '--sync']), patch('titlovi.API') as api, \
                patch('titlovi.video_info', return_value=(23.976, 3600.0)), patch('builtins.print'), \
                patch('titlovi.alass_path', return_value=self.fake_alass(3.0)):
            self.assertEqual(t.main(), 0)
            api.assert_not_called()
        originals = {(root / name).read_text() for name in ('Film.2020.zh.srt', 'Film.2020.zh.1.srt')}
        self.assertEqual(len(originals), 1)
        self.assertIn('00:01:00,000', originals.pop())
        self.assertFalse((root / 'Film.2020.zh.2.srt').exists())
        self.assertFalse((root / 'Drugi.zh.srt').exists())
        self.assertIn('00:01:03,000', (root / 'Film.2020.en.srt').read_text())
        self.assertEqual(t.subtitle_files(video), [root / 'Film.2020.en.srt', root / 'Film.2020.hr.srt'])
        (root / 'Film.2020.en.srt').unlink()
        (root / 'Film.2020.hr.srt').unlink()
        self.assertIsNone(t.existing_subtitle(video))

    def test_repair_respects_setting(self):
        target = self.srt_file()
        for enabled, expected in ((True, 1), (False, 0)):
            with patch('titlovi.setting', return_value=enabled), patch('titlovi.fit_timing') as fit, \
                    patch('titlovi.sync_audio') as sync:
                t.repair(self.path, target, 25.0)
                fit.assert_called_once_with(self.path, target, 25.0, backup=False)
                self.assertEqual(sync.call_count, expected)
