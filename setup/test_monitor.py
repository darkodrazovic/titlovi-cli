from unittest import TestCase
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path
from io import BytesIO
import os
import time
import monitor as m


class Monitor(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.video = self.root / 'Most.mp4'
        self.state = {}
        with self.video.open('wb') as file:
            file.truncate(100_000_000)
        self.api = self.enterContext(patch('monitor.t.API'))
        self.idle = self.enterContext(patch('monitor.idle', return_value=True))
        self.choose = self.enterContext(patch('monitor.t.choose', return_value=None))

    def scan(self):
        m.scan([self.root], self.state)

    def test_marker(self):
        self.scan()
        self.api.assert_not_called()
        self.scan()
        self.scan()
        self.choose.assert_called_once()
        self.assertTrue(m.marked(self.video))
        (self.root / m.MARK).unlink()
        self.scan()
        self.scan()
        self.assertEqual(self.choose.call_count, 2)

    def test_ai_translation_replaced_later(self):
        ai = self.root / 'Most.sr.ai.srt'
        ai.write_text('ai')
        self.api.return_value.exhausted = False
        with patch('monitor.t.replace_ai', return_value=None) as replace:
            self.scan()
            replace.assert_not_called()            # prevod je svež
            week = time.time() - 8 * 86400
            os.utime(ai, (week, week))
            self.scan()
            self.scan()
            replace.assert_called_once()           # sledeća provera tek za nedelju dana
            self.state['ai_checked'][str(self.video)] = week
            replace.side_effect = OSError('mreža')
            self.scan()
            self.assertGreater(self.state['until'], time.time())
            self.state = {}
            replace.reset_mock(side_effect=True)
            old = time.time() - 200 * 86400
            os.utime(ai, (old, old))
            self.scan()
            replace.assert_not_called()            # posle pola godine odustaje

    def test_busy_or_changed(self):
        self.scan()
        self.idle.return_value = False
        self.scan()
        self.idle.return_value = True
        self.scan()
        with self.video.open('ab') as f:
            f.write(b'x')
        self.scan()
        self.api.assert_not_called()

    def test_old_video(self):
        os.utime(self.video, (0, time.time()-365*86400))
        self.scan()
        self.scan()
        self.choose.assert_called_once_with(self.api.return_value, self.video, ('hr','sr','bs','en'))
        self.assertTrue(m.marked(self.video))

    def test_manual_and_monitor_share_marker(self):
        with patch('sys.argv', ['titlovi', str(self.root), '--dry-run']):
            m.t.main()
        self.assertFalse(m.marked(self.video))
        self.choose.reset_mock()
        with patch('sys.argv', ['titlovi', str(self.root)]):
            m.t.main()
            m.t.main()
        self.scan()
        self.scan()
        self.choose.assert_called_once()
        self.assertTrue(m.marked(self.video))

    def test_marker_applies_only_to_its_video(self):
        other = self.root / 'Other.mkv'
        with other.open('wb') as f:
            f.truncate(100_000_000)
        for _ in range(4):
            self.scan()
        self.assertEqual([c.args[1].name for c in self.choose.call_args_list], ['Most.mp4', 'Other.mkv'])
        self.assertTrue(m.marked(self.video))
        self.assertTrue(m.marked(other))
        late = self.root / 'Novi.mkv'
        with late.open('wb') as f:
            f.truncate(100_000_000)
        self.assertFalse(m.marked(late))
        self.scan()
        self.scan()
        self.assertEqual(self.choose.call_count, 3)

    def test_legacy_marker_blocks_folder(self):
        (self.root / m.MARK).write_text('Titlovi nisu pronadjeni.')
        for _ in range(3):
            self.scan()
        self.choose.assert_not_called()
        self.assertTrue(m.marked(self.video))

    def test_limit(self):
        self.choose.side_effect = m.HTTPError('url',406,'quota',{},BytesIO(b'{}'))
        self.scan()
        self.scan()
        self.scan()
        self.assertFalse(m.marked(self.video))
        self.choose.assert_called_once()
        self.assertGreater(self.state['until'],time.time())

    def test_busy_after_search(self):
        self.choose.return_value = ('hr', 1)
        self.idle.side_effect = [True,True,False]
        with patch('monitor.t.download') as download:
            self.scan()
            self.scan()
            download.assert_not_called()
        self.assertFalse(m.marked(self.video))

    def test_real_open_file(self):
        from importlib import util
        spec = util.spec_from_file_location('real_monitor', m.__file__)
        real = util.module_from_spec(spec)
        spec.loader.exec_module(real)
        with self.video.open('rb'):
            self.assertFalse(real.idle(self.video))
        self.assertTrue(real.idle(self.video))

    def test_symlink_root(self):
        library = self.root / 'library'
        nested = library / 'season'
        nested.mkdir(parents=True)
        self.video.rename(nested / self.video.name)
        link = self.root / 'Serije'
        link.symlink_to(library, target_is_directory=True)
        self.assertEqual([p for p, _ in m.candidates([link])],
                         [link / 'season' / self.video.name])

    def test_stability_and_permissions_log(self):
        with patch('monitor.t.report') as report:
            self.scan()
            self.assertIn('Čeka potvrdu stabilnosti: 1', report.call_args.args[0])
            with patch('monitor.os.access', return_value=False):
                self.scan()
            self.assertIn('bez prava upisa: 1', report.call_args.args[0])
            self.api.assert_not_called()
            self.scan()
            self.choose.assert_called_once()

    def test_recursive_stop_and_removal(self):
        branch = self.root / 'Serije'
        sub = branch / 'A' / 'S01'
        sub.mkdir(parents=True)
        video = self.video.rename(sub / self.video.name)
        marker = branch / 'Ne trazi titlove.txt'
        marker.touch()
        link = self.root / 'link'
        link.symlink_to(sub, target_is_directory=True)
        for folder in (self.root, branch, sub, link):
            self.assertEqual(list(m.candidates([folder])), [])
            with patch('sys.argv', ['titlovi', str(folder)]):
                self.assertEqual(m.t.main(), 0)
        self.api.assert_not_called()
        with (self.root / 'Other.mp4').open('wb') as f:
            f.truncate(100_000_000)
        self.assertEqual([p.name for p, _ in m.candidates([self.root])], ['Other.mp4'])
        marker.unlink()
        self.assertIn(video, [p for p, _ in m.candidates([self.root])])
        (branch / m.MARK).touch()
        self.assertIn(video, [p for p, _ in m.candidates([self.root])])

    def test_friendly_folder_name(self):
        for name, expected in [('Grad.2049.2017.1080p.mkv', 'Grad 2049 (2017)'),
                               ("Markov's.Dan.1993.mkv", "Markov's Dan (1993)"),
                               ('the.vrata.1999.x264-2020.mkv', 'The Vrata (1999)')]:
            self.assertEqual(m.friendly_movie_folder(Path(name)), expected)

    def test_broken_state(self):
        file = self.root / 'state.json'
        for content in ('{nedovrseno', '[]', '{"until": "sutra"}'):
            file.write_text(content)
            self.assertEqual(m.load_state(file), {})
            self.assertFalse(file.exists())
            self.assertEqual((self.root / 'state.json.bad').read_text(), content)
        self.assertEqual(m.load_state(file), {})
        file.write_text('{"seen": {}, "until": 5}')
        self.assertEqual(m.load_state(file), {'seen': {}, 'until': 5})

    def test_organize_downloads_option(self):
        for enabled in (True, False):
            with patch('monitor.ORGANIZE_DOWNLOADS', enabled), \
                    patch('monitor.organize_download', side_effect=lambda path: path) as organize:
                self.state = {}
                self.scan()
                self.scan()
                self.assertEqual(organize.called, enabled)
            m.MARK and (self.root / m.MARK).unlink(missing_ok=True)

    def test_organize_downloads_config(self):
        self.assertEqual(m.load_config(), m.CONFIG)
        for config, expected in [({}, True), ({'organize_downloads': True}, True),
                                 ({'organize_downloads': False}, False)]:
            self.assertEqual(config.get('organize_downloads') is not False, expected)

    def make_video(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('wb') as f:
            f.truncate(100_000_000)
        return path

    def test_downloads_subfolder_renamed_and_cleaned(self):
        self.video.unlink()
        folder = self.root / 'Grad.2049.2017.1080p'
        self.make_video(folder / 'Grad.2049.2017.1080p.mkv')
        for name in ('cover.jpg', 'Screen.PNG', 'Sajt.txt', 'movie.nfo'):
            (folder / name).touch()
        (folder / 'Subs').mkdir()
        (folder / 'Subs' / 'thumb.jpg').touch()
        with patch('monitor.DOWNLOADS', self.root), patch('monitor.ORGANIZE_DOWNLOADS', True):
            self.scan()
            self.scan()
        target = self.root / 'Grad 2049 (2017)'
        self.assertFalse(folder.exists())
        self.assertEqual(sorted(p.name for p in target.iterdir()),
                         sorted(['Grad.2049.2017.1080p.mkv', 'Subs', 'movie.nfo', m.MARK]))
        self.assertTrue((target / 'Subs' / 'thumb.jpg').exists())

    def test_downloads_subfolder_without_movie_name_untouched(self):
        self.video.unlink()
        folder = self.root / 'Odmor'
        self.make_video(folder / 'VID_20240101.mp4')
        (folder / 'slika.jpg').touch()
        with patch('monitor.DOWNLOADS', self.root), patch('monitor.ORGANIZE_DOWNLOADS', True):
            self.scan()
            self.scan()
        self.assertTrue((folder / 'slika.jpg').exists())

    def test_downloads_root_video_moved_only_with_subtitle(self):
        self.video.unlink()
        video = self.make_video(self.root / 'The.Vrata.1999.mkv')
        (self.root / 'notes.txt').touch()
        with patch('monitor.DOWNLOADS', self.root), patch('monitor.ORGANIZE_DOWNLOADS', True):
            self.scan()
            self.scan()
            self.assertTrue(video.exists())
            self.assertTrue(m.marked(video))
            (self.root / m.MARK).unlink()
            self.choose.return_value = ('sr', 1)
            with patch('monitor.t.download') as download:
                self.state = {}
                self.scan()
                self.scan()
        target = self.root / 'The Vrata (1999)'
        self.assertFalse(video.exists())
        self.assertTrue((target / video.name).exists())
        download.assert_called_once_with(self.api.return_value, 1, target / 'The.Vrata.1999.sr.srt')
        self.assertTrue((self.root / 'notes.txt').exists())

    def test_downloads_root_video_stays_when_disabled(self):
        self.video.unlink()
        video = self.make_video(self.root / 'The.Vrata.1999.mkv')
        self.choose.return_value = ('sr', 1)
        with patch('monitor.DOWNLOADS', self.root), patch('monitor.ORGANIZE_DOWNLOADS', False), \
                patch('monitor.t.download') as download:
            self.scan()
            self.scan()
        download.assert_called_once_with(self.api.return_value, 1, self.root / 'The.Vrata.1999.sr.srt')
        self.assertTrue(video.exists())

    def test_downloads_already_processed_folder_cleaned(self):
        self.video.unlink()
        done = self.root / 'Primer (2015)'
        self.make_video(done / 'Primer.2015.720p.mp4')
        (done / 'Primer.2015.720p.hr.srt').touch()
        (done / 'www.SAJT.COM.jpg').touch()
        other = self.root / 'Odmor'
        self.make_video(other / 'VID_20240101.mp4')
        (other / 'VID_20240101.srt').touch()
        (other / 'slika.jpg').touch()
        waiting = self.root / 'Drugi (2010)'
        self.make_video(waiting / 'Drugi.2010.mp4')
        (waiting / 'cover.jpg').touch()
        with patch('monitor.DOWNLOADS', self.root), patch('monitor.ORGANIZE_DOWNLOADS', True):
            self.scan()
        self.assertFalse((done / 'www.SAJT.COM.jpg').exists())
        self.assertTrue((done / 'Primer.2015.720p.hr.srt').exists())
        self.assertTrue((other / 'slika.jpg').exists())
        self.assertTrue((waiting / 'cover.jpg').exists())

    def test_embedded_subtitle_skips_search(self):
        with patch('monitor.t.search_languages', return_value=((), 'hr')) as languages:
            for _ in range(4):
                self.scan()
            languages.assert_called_once()
        self.api.assert_not_called()
        self.assertFalse(m.marked(self.video))
        with self.video.open('ab') as f:
            f.write(b'x')
        with patch('monitor.t.search_languages', return_value=(('hr', 'sr', 'bs'), 'en')):
            self.scan()
            self.scan()
            self.choose.assert_called_once_with(self.api.return_value, self.video, ('hr', 'sr', 'bs'))
            self.scan()
        self.choose.assert_called_once()
        self.assertFalse((self.root / m.MARK).exists())

    def test_downloads_episodes(self):
        self.video.unlink()
        self.assertIsNone(m.friendly_movie_folder(Path('Serija.2019.S01E02.1080p.mkv')))
        season = self.root / 'Serija.2019.S01.1080p'
        self.make_video(season / 'Serija.2019.S01E02.1080p.mkv')
        (season / 'poster.jpg').touch()
        loose = self.make_video(self.root / 'Serija.2019.S01E03.mkv')
        self.choose.return_value = ('sr', 1)
        with patch('monitor.DOWNLOADS', self.root), patch('monitor.ORGANIZE_DOWNLOADS', True), \
                patch('monitor.t.download'):
            self.scan()
            self.scan()
        self.assertTrue(season.exists())
        self.assertFalse((season / 'poster.jpg').exists())
        self.assertTrue(loose.exists())
        self.assertFalse((self.root / 'Serija (2019)').exists())


class TestMoveToMovies(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.downloads = Path(tmp.name).resolve() / 'Downloads'
        self.movies = self.downloads.parent / 'Filmovi'
        self.downloads.mkdir()
        self.movies.mkdir()
        for args in ((m, 'DOWNLOADS', self.downloads), (m, 'MOVIES', self.movies),
                     (m, 'ORGANIZE_DOWNLOADS', True), (m.t, 'MIN_VIDEO_BYTES', 1)):
            self.enterContext(patch.object(*args))
        self.idle = self.enterContext(patch.object(m, 'idle', return_value=True))
        self.report = self.enterContext(patch.object(m.t, 'report'))

    def movie(self, folder, stem='Film.2020.1080p', subtitle='.sr.srt'):
        folder = self.downloads / folder
        folder.mkdir(exist_ok=True)
        (folder / f'{stem}.mkv').write_bytes(b'x')
        if subtitle:
            (folder / (stem + subtitle)).write_text('titl')
        return folder

    def test_downloaded_through_main(self):
        self.movie('Film.2020.1080p', subtitle=None)
        with patch.object(m, 'STATE', self.downloads.parent / 'state'), patch.object(m, 'ROOTS', (self.downloads,)), \
                patch.object(m.t, 'API') as api, patch.object(m.t, 'choose', return_value=('sr', 1)), \
                patch.object(m.t, 'search_languages', return_value=(('sr',), None)), \
                patch.object(m.t, 'finish', side_effect=lambda api, path, target, fps: target), \
                patch.object(m.t, 'download', side_effect=lambda api, i, target: target.write_text('titl')):
            api.return_value.exhausted = False
            m.main()
            m.main()
        self.assertEqual(sorted(p.name for p in (self.movies / 'Film (2020)').iterdir()),
                         ['Film.2020.1080p.mkv', 'Film.2020.1080p.sr.srt'])
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_translated(self):
        self.movie('Film.2020.1080p', subtitle='.sr.ai.srt')
        (self.downloads / 'Drugi.2010.mkv').write_bytes(b'x')
        (self.downloads / 'Drugi.2010.sr.ai.srt').write_text('ai')
        self.movie('Tudji (2011)', 'Tudji.2011')  # titl nije preuzeo monitor
        stop = self.movie('Stop.2012', 'Stop.2012', '.sr.ai.srt') / 'Ne trazi titlove.txt'
        stop.touch()
        m.move_finished({})
        self.assertEqual(sorted(p.name for p in self.movies.iterdir()), ['Drugi (2010)', 'Film (2020)'])
        self.assertEqual([p.name for p in self.downloads.iterdir() if p != stop.parent], ['Tudji (2011)'])
        self.assertTrue(stop.exists())

    def test_embedded_through_scan(self):
        self.movie('Film.2020.1080p', subtitle=None)
        (self.downloads / 'Drugi.2010.mkv').write_bytes(b'x')
        self.movie('Serija.S01', 'Serija.2019.S01E02', subtitle=None)
        state = {}
        with patch.object(m.t, 'search_languages', return_value=((), 'hr')), patch.object(m.t, 'API') as api:
            for _ in range(2):
                m.scan((self.downloads,), state)
                state = m.json.loads(m.json.dumps(state))
                m.move_finished(state)
            api.assert_not_called()
        self.assertEqual(sorted(p.name for p in self.movies.iterdir()), ['Drugi (2010)', 'Film (2020)'])
        self.assertEqual([p.name for p in self.downloads.iterdir()], ['Serija.S01'])
        self.assertEqual(state['to_move'], {})

    def test_other_disk(self):
        folder = self.movie('Film (2020)')
        (self.movies / '.Film (2020).titlovi').mkdir()  # ostatak prekinutog kopiranja
        state = {'to_move': {str(folder): None}}
        real = Path.stat

        def fake(path, **kwargs):
            info = real(path, **kwargs)
            return os.stat_result(list(info[:2]) + [info[2] + 1] + list(info[3:])) if path == self.movies else info
        with patch.object(Path, 'stat', fake), \
                patch.object(m.shutil, 'copytree', side_effect=OSError('disk pun')):
            m.move_finished(state)
        self.assertTrue(folder.exists())
        self.assertEqual(state['to_move'], {str(folder): 'disk pun'})
        with patch.object(Path, 'stat', fake):
            m.move_finished(state)
        self.assertEqual([p.name for p in self.movies.iterdir()], ['Film (2020)'])
        self.assertFalse(folder.exists())
        self.assertEqual(state['to_move'], {})

    def test_not_moved(self):
        folder = self.movie('Film (2020)')
        other = self.movie('Film.2020.720p')   # preimenovanje nije uspelo
        state = {'to_move': {str(folder): None, str(other): None, str(self.downloads): None}}
        self.idle.return_value = False
        m.move_finished(state)
        self.assertEqual(list(state['to_move']), [str(folder)])
        self.idle.return_value = True
        (self.movies / 'Film (2020)').mkdir()
        self.report.reset_mock()
        m.move_finished(state)
        m.move_finished(state)
        self.report.assert_called_once()
        self.assertTrue(folder.exists() and other.exists())
        self.assertEqual(list((self.movies / 'Film (2020)').iterdir()), [])


class TestEmbeddedMove(TestCase):
    def run_scan(self, languages, inside, organize=True):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'Downloads'
            root.mkdir()
            video = root / 'Film 2026 1080p WEB-DL.mkv'
            video.write_bytes(b'x')
            with patch.object(m, 'DOWNLOADS', root), patch.object(m, 'ORGANIZE_DOWNLOADS', organize), \
                    patch.object(m.t, 'MIN_VIDEO_BYTES', 1), patch.object(m, 'idle', return_value=True), \
                    patch.object(m.t, 'search_languages', return_value=(languages, inside)) as search, \
                    patch.object(m.t, 'API') as api, patch.object(m.t, 'choose', return_value=None), \
                    patch.object(m.t, 'rename_folders'), patch.object(m.t, 'report'):
                api.return_value.exhausted = False
                state = {}
                for _ in range(3):
                    m.scan((root,), state)
                expected = root / 'Film (2026)' / video.name if organize else video
                self.assertTrue(expected.is_file())
                self.assertEqual(video.exists(), not organize)
                self.assertEqual(list(state['embedded']), [str(expected)])
                self.assertEqual(search.call_count, 1)

    def test_embedded_preferred_language(self):
        self.run_scan((), 'hr')

    def test_embedded_english_without_better_match(self):
        self.run_scan(('hr', 'sr', 'bs'), 'en')

    def test_organizing_disabled(self):
        self.run_scan((), 'hr', organize=False)
