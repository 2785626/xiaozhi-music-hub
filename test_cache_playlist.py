"""Cached-songs playlist: pinning, one-shot SQLite reads and optional paging."""
import datetime
import hashlib
import json
import os
import time
import xml.etree.ElementTree as ET
from unittest.mock import patch

from media import CACHE_PLAYLIST
from test_service import HTTPFixture, insert, record


def stamp(value):
    return datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))


class CachePlaylistTests(HTTPFixture):
    def cached(self, key, age=0):
        path = self.app.media.folder / (key + '.mp3')
        path.write_bytes(self.audio + key.encode())
        os.utime(path, (time.time() - age,) * 2)
        song = self.app.catalog.song(key)
        return self.app.media.register(key, song, path, 180,
                                       hashlib.sha256(path.read_bytes()).hexdigest())

    def seed(self, count):
        keys = []
        for index in range(count):
            key = (self.ids[index] if index < len(self.ids)
                   else insert(self.app.catalog, record('extra-%d' % index)))
            self.cached(key, age=count - index)
            keys.append(key)
        return keys

    def test_pinned_even_with_future_public_playlist_and_stalled_downloads(self):
        future = '2099-01-01T00:00:00Z'
        with self.app.catalog.connect() as db:
            db.execute('INSERT OR REPLACE INTO boards VALUES (?,?,?,?,?,?)',
                       ('future-board', 'netease', '未来歌单', 2, json.dumps(self.ids), future))
        self.seed(3)
        # Simulate a long pause in background downloads: cache_changed is stale.
        with self.app.catalog.connect() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('cache_changed',?)",
                       (json.dumps(time.time() - 3 * 3600),))

        lists = self.api('getPlaylists')['playlists']['playlist']
        self.assertEqual(lists[0]['id'], CACHE_PLAYLIST)
        pinned = lists[0]
        self.assertTrue(all(stamp(pinned['changed']) > stamp(item['changed']) for item in lists[1:]))
        self.assertTrue(all(stamp(pinned['created']) > stamp(item['created']) for item in lists[1:]))
        for key in ('changed', 'created'):
            ordered = sorted(lists, key=lambda item: stamp(item[key]), reverse=True)
            self.assertEqual(ordered[0]['id'], CACHE_PLAYLIST)

        _, _, body = self.request('getPlaylists', {'f': 'xml'})
        xml_lists = ET.fromstring(body).find('{*}playlists')
        self.assertEqual(xml_lists[0].attrib['id'], CACHE_PLAYLIST)
        self.assertTrue(all(stamp(xml_lists[0].attrib['changed']) > stamp(item.attrib['changed'])
                            for item in list(xml_lists)[1:]))

        single = self.api('getPlaylist', {'id': CACHE_PLAYLIST})['playlist']
        self.assertGreater(stamp(single['changed']), stamp(future))

    def test_bulk_entries_match_per_song_entries_and_use_constant_connections(self):
        keys = self.seed(12)
        self.api('star', {'id': 'cache-' + keys[0]})
        original = self.app.catalog.connect
        calls = []

        def counting():
            calls.append(1)
            return original()

        with patch.object(self.app.catalog, 'connect', side_effect=counting):
            playlist = self.api('getPlaylist', {'id': CACHE_PLAYLIST})['playlist']
        self.assertEqual(len(playlist['entry']), 12)
        self.assertLessEqual(len(calls), 8, 'per-song DB connections came back')

        by_id = {item['id']: item for item in playlist['entry']}
        for key in keys:
            self.assertEqual(by_id['cache-' + key], self.app.media.entry(key))
        self.assertTrue(by_id['cache-' + keys[0]].get('starred'))

    def test_optional_paging_returns_requested_slice_and_default_is_full(self):
        self.seed(6)
        full = self.api('getPlaylist', {'id': CACHE_PLAYLIST})['playlist']
        self.assertEqual((full['songCount'], len(full['entry'])), (6, 6))
        page = self.api('getPlaylist', {'id': CACHE_PLAYLIST, 'size': '2', 'offset': '2'})['playlist']
        self.assertEqual([item['id'] for item in page['entry']],
                         [item['id'] for item in full['entry'][2:4]])
        beyond = self.api('getPlaylist', {'id': CACHE_PLAYLIST, 'size': '2', 'offset': '100'})['playlist']
        self.assertEqual(beyond['entry'], [])
        self.assertEqual(beyond['songCount'], 6)
        _, _, xml = self.request('getPlaylist', {'id': CACHE_PLAYLIST, 'size': '1', 'f': 'xml'})
        self.assertEqual(len(ET.fromstring(xml).findall('.//{*}entry')), 1)
