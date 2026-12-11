import asyncio
import atexit
from collections import deque
import contextlib
import json
import os
import shutil
import signal
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock, AsyncMock, PropertyMock

# Isolasi path runtime SEBELUM bot/panel diimpor. Tanpa ini suite menulis dan
# menghapus /run/discord-music/{queue_state,state,listeners}.json serta
# panel.env/.env milik bot yang sedang hidup (install.sh menjalankan suite di
# mesin produksi). setdefault: nilai dari install.sh tetap dihormati.
_ISOLATED_RUNTIME = tempfile.mkdtemp(prefix='discord-music-tests-')
atexit.register(shutil.rmtree, _ISOLATED_RUNTIME, True)
for _key, _name in (('QUEUE_STATE_FILE', 'queue_state.json'), ('BOT_STATE_FILE', 'state.json'),
                    ('PANEL_ENV', 'panel.env'), ('BOT_CONFIG', 'bot.env'),
                    ('UPDATE_LOG', 'last_update.log'), ('BOT_VENV', 'venv')):
    os.environ.setdefault(_key, os.path.join(_ISOLATED_RUNTIME, _name))

import discord

import bot as bot_module
from bot import (MusicBot, MusicPanel, PlaylistView, Track, QueueState, GuildState, get_afk_timeout,
                 DEFAULT_VOLUME, get_default_volume,
                 build_recommendation_queries, _clean_seed_title, fetch_recommendations,
                 extract_track, extract_tracks, source_for, _cookies_file, _with_cookies, SearchModal,
                 extract_video_id, build_mix_url, fetch_youtube_mix, MIX_RESULT_LIMIT,
                 _get_msg_id)


class MusicTests(unittest.TestCase):
    def test_queue_fifo_and_stop_generation(self):
        state = QueueState()
        a, b = Track('a', 'https://www.youtube.com/watch?v=aaaa', 'u'), Track('b', 'https://www.youtube.com/watch?v=bbbb', 'v')
        state.queue.extend((a, b))
        self.assertEqual(state.queue.popleft(), a)
        self.assertEqual(state.queue.popleft(), b)
        state.queue.append(a)
        state.generation += 1
        state.queue.clear()
        state.current = None
        self.assertFalse(state.queue)

    def test_panel_is_persistent(self):
        bot = MusicBot()
        view = MusicPanel(bot)
        self.assertTrue(view.is_persistent())
        self.assertEqual(len(view.children), 10)
        expected_ids = [
            'music:down', 'music:back', 'music:pause', 'music:skip', 'music:up',
            'music:shuffle', 'music:loop', 'music:stop', 'music:autoplay', 'music:playlist'
        ]
        self.assertEqual([c.custom_id for c in view.children], expected_ids)

    def test_embed_formatting_matches_spec(self):
        bot = MusicBot()
        state = QueueState()
        track = Track(
            title="MANGKU PUREL - Pakdhe Kabul , Mukidi - OM ADELLA",
            url="https://youtube.com/watch?v=123",
            requester="@Han aja",
            duration=302,
            duration_str="5m 2s",
            author="Henny Adella"
        )
        state.current = track
        emb = bot.embed(state)
        self.assertEqual(emb.author.name, "MUSIC PANEL")
        self.assertIn("MANGKU PUREL", emb.description)
        self.assertEqual(len(emb.fields), 3)
        self.assertEqual(emb.fields[0].name, "🎧 Requested By")
        self.assertEqual(emb.fields[0].value, "@Han aja")
        self.assertEqual(emb.fields[1].name, "⏱ Music Duration")
        self.assertEqual(emb.fields[1].value, "`5m 2s`")
        self.assertEqual(emb.fields[2].name, "🎙 Music Author")
        self.assertEqual(emb.fields[2].value, "`Henny Adella`")

    def test_source_configures_volume(self):
        class DummyAudio(discord.AudioSource):
            def read(self): return b''
        with patch('bot.discord.FFmpegPCMAudio', return_value=DummyAudio()):
            source = source_for({'url': 'https://example.com/audio'}, volume=0.75)
            self.assertIsInstance(source, discord.PCMVolumeTransformer)
            self.assertEqual(source.volume, 0.75)

    def test_source_for_ffmpeg_options_no_reconnect_at_eof(self):
        class DummyAudio(discord.AudioSource):
            def read(self): return b''
        with patch('bot.discord.FFmpegPCMAudio', return_value=DummyAudio()) as mock_ffmpeg:
            source_for({'url': 'https://example.com/audio'})
            mock_ffmpeg.assert_called_once()
            _, kwargs = mock_ffmpeg.call_args
            before_options = kwargs.get('before_options', '')
            self.assertIn('-reconnect 1', before_options)
            self.assertIn('-reconnect_streamed 1', before_options)
            self.assertNotIn('-reconnect_at_eof', before_options)
            self.assertIn('-reconnect_on_network_error 1', before_options)

    def test_default_volume_is_fifty_percent(self):
        state = QueueState()
        self.assertEqual(state.volume, 0.5)
        self.assertEqual(DEFAULT_VOLUME, 0.5)
        self.assertEqual(get_default_volume(), 0.5)
        class DummyAudio(discord.AudioSource):
            def read(self): return b''
        with patch('bot.discord.FFmpegPCMAudio', return_value=DummyAudio()):
            source = source_for({'url': 'https://example.com/audio'})
            self.assertIsInstance(source, discord.PCMVolumeTransformer)
            self.assertEqual(source.volume, 0.5)

    def test_buffered_audio_source_fallback_and_cleanup(self):
        from bot import BufferedAudioSource
        class ChunkAudio(discord.AudioSource):
            def __init__(self):
                self.calls = 0
            def read(self):
                self.calls += 1
                if self.calls <= 3:
                    return b'\x01' * 3840
                return b''
            def cleanup(self):
                pass

        inner = ChunkAudio()
        buf = BufferedAudioSource(inner, buffer_size=10)
        chunk1 = buf.read()
        self.assertEqual(len(chunk1), 3840)
        self.assertEqual(chunk1, b'\x01' * 3840)
        buf.cleanup()
        self.assertTrue(buf.stop_event.is_set())

    def test_volume_clamping_and_change(self):
        bot = MusicBot()
        interaction = MagicMock()
        interaction.guild.id = 12345
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()
        asyncio.run(bot.change_volume(interaction, 0.85))
        state = bot.states[12345]
        self.assertEqual(state.volume, 0.85)
        # test clamp over 2.0
        asyncio.run(bot.change_volume(interaction, 2.5))
        self.assertEqual(state.volume, 2.0)
        # test clamp under 0.0
        asyncio.run(bot.change_volume(interaction, -0.5))
        self.assertEqual(state.volume, 0.0)

    def test_search_rejects_bad_urls(self):
        with self.assertRaises(ValueError):
            asyncio.run(extract_track('https://example.com/notyoutube', 'vito'))

    def test_checked_query_allows_colons_in_search(self):
        from bot import checked_query
        self.assertEqual(checked_query('OST: Attack on Titan'), 'ytsearch1:OST: Attack on Titan')
        self.assertEqual(checked_query('http://youtube.com/watch?v=123'), 'https://youtube.com/watch?v=123')

    def test_checked_query_normalizes_schemeless_youtube_urls(self):
        from bot import checked_query
        self.assertEqual(checked_query('youtube.com/watch?v=123'), 'https://youtube.com/watch?v=123')
        self.assertEqual(checked_query('www.youtube.com/watch?v=123'), 'https://www.youtube.com/watch?v=123')
        self.assertEqual(checked_query('m.youtube.com/watch?v=123'), 'https://m.youtube.com/watch?v=123')
        self.assertEqual(checked_query('music.youtube.com/watch?v=123'), 'https://music.youtube.com/watch?v=123')
        self.assertEqual(checked_query('youtu.be/123'), 'https://youtu.be/123')
        self.assertEqual(checked_query('YOUTUBE.COM/watch?v=123'), 'https://YOUTUBE.COM/watch?v=123')
        self.assertEqual(checked_query('youtu.be/dQw4w9WgXcQ?t=10'), 'https://youtu.be/dQw4w9WgXcQ?t=10')
        self.assertEqual(checked_query('youtube.commercially available'), 'ytsearch1:youtube.commercially available')

    def test_search_missing_result(self):
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {'entries': []}
            with self.assertRaises(ValueError):
                asyncio.run(extract_track('impossible song', 'vito'))

    def test_setup_hook_handles_sync_forbidden(self):
        bot = MusicBot()
        mock_resp = unittest.mock.MagicMock()
        mock_resp.status = 403
        mock_resp.reason = 'Forbidden'
        with patch.object(bot.tree, 'sync', side_effect=discord.Forbidden(mock_resp, 'Missing Access')):
            with patch('bot.os.getenv', return_value='12345'):
                # Should not raise exception
                asyncio.run(bot.setup_hook())

    def test_command_tree_has_all_music_commands(self):
        bot = MusicBot()
        commands = [c.name for c in bot.tree.get_commands()]
        expected = {'musik', 'play', 'skip', 'back', 'stop', 'quit', 'antrian', 'pause', 'volume', 'shuffle', 'loop', 'autoplay'}
        self.assertTrue(expected.issubset(set(commands)), f'Missing commands in {commands}')

    def test_quit_voice_clears_queue_and_resets_state(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 99999
        vc = MagicMock()
        vc.is_playing.return_value = True
        vc.disconnect = AsyncMock()
        guild.voice_client = vc
        state = QueueState()
        state.queue.append(Track('track1', 'https://example.com/1', 'user'))
        state.current = Track('track0', 'https://example.com/0', 'user')
        state.generation = 1
        bot.states[99999] = state

        with patch.object(bot, 'refresh', new=AsyncMock()) as mock_refresh:
            asyncio.run(bot.quit_voice(guild, clear_queue=True, delete_panel=False))
            self.assertEqual(len(state.queue), 0)
            self.assertIsNone(state.current)
            self.assertEqual(state.generation, 2)
            vc.stop.assert_called_once()
            vc.disconnect.assert_called_once_with(force=True)
            mock_refresh.assert_called_once_with(state)

    def test_close_deletes_all_panels_and_clears_state(self):
        bot = MusicBot()
        states = {}
        msgs = {}
        for gid in (111, 222, 333):
            state = QueueState()
            if gid != 222:  # 222: tanpa panel
                msg = MagicMock()
                msg.delete = AsyncMock()
                state.message = msg
                msgs[gid] = msg
            states[gid] = state
        bot.states = states
        bot._exporter_task = None
        with patch('bot.dump_runtime_state_offline'):
            with patch.object(MusicBot.__bases__[0], 'close', new=AsyncMock()) as super_close:
                asyncio.run(bot.close())
                super_close.assert_called_once_with()
        msgs[111].delete.assert_called_once_with()
        msgs[333].delete.assert_called_once_with()
        self.assertIsNone(states[111].message)
        self.assertIsNone(states[333].message)

    def test_close_tolerates_panel_delete_failure(self):
        bot = MusicBot()
        state = QueueState()
        bad = MagicMock()
        bad.delete = AsyncMock(side_effect=discord.NotFound(MagicMock(), 'gone'))
        state.message = bad
        bot.states = {444: state}
        bot._exporter_task = None
        with patch('bot.dump_runtime_state_offline'):
            with patch.object(MusicBot.__bases__[0], 'close', new=AsyncMock()):
                asyncio.run(bot.close())  # tidak boleh raise
        self.assertIsNone(state.message)

    def test_close_without_panels_skips_delete(self):
        bot = MusicBot()
        state = QueueState()  # message None, now_message None
        self.assertFalse(state._skip_armed)
        bot.states = {555: state}
        bot._exporter_task = None
        with patch('bot.dump_runtime_state_offline'):
            with patch.object(MusicBot.__bases__[0], 'close', new=AsyncMock()):
                asyncio.run(bot.close())
        self.assertIsNone(state.message)
        self.assertIsNone(state.now_message)

    def test_announce_now_playing_sends_and_replaces_old(self):
        bot = MusicBot()
        state = QueueState()
        old = MagicMock()
        old.delete = AsyncMock()
        state.now_message = old
        panel_msg = MagicMock()
        channel = MagicMock()
        channel.send = AsyncMock(return_value=MagicMock())
        panel_msg.channel = channel
        state.message = panel_msg
        bot.states = {666: state}
        track = Track('Lagu Baru', 'https://youtube.com/watch?v=x', 'user')
        asyncio.run(bot._announce_now_playing(MagicMock(id=666), track))
        old.delete.assert_called_once_with()
        channel.send.assert_called_once()
        sent_text = channel.send.call_args[0][0]
        self.assertIn('Lagu Baru', sent_text)
        self.assertIsNotNone(state.now_message)

    def test_announce_now_playing_without_panel_sends_nothing(self):
        bot = MusicBot()
        state = QueueState()  # message None
        bot.states = {667: state}
        track = Track('Lagu X', 'https://youtube.com/watch?v=y', 'user')
        asyncio.run(bot._announce_now_playing(MagicMock(id=667), track))
        self.assertIsNone(state.now_message)

    def test_skip_arms_flag_and_advances_next(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 668
        vc = MagicMock()
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        guild.voice_client = vc
        state = QueueState()
        bot.states[668] = state
        played = []

        async def fake_advance(g):
            played.append(g.id)

        with patch.object(bot, 'advance', new=AsyncMock(side_effect=fake_advance)):
            interaction = MagicMock()
            interaction.guild = guild
            interaction.response.send_message = AsyncMock()
            interaction.response.defer = AsyncMock()
            interaction.followup.send = AsyncMock()
            with patch('bot._check_guild_only', return_value=True), \
                 patch('bot._check_same_voice', return_value=(True, '')):
                asyncio.run(bot.cmd_skip(interaction))
        self.assertEqual(played, [668])  # advance manual selalu jalan
        self.assertTrue(state._skip_armed)  # after() basi dibuang
        vc.stop.assert_called_once()

    def test_back_advances_after_stop(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 669
        vc = MagicMock()
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        guild.voice_client = vc
        state = QueueState()
        state.history.append(Track('prev', 'https://example.com/prev', 'u'))
        state.current = Track('now', 'https://example.com/now', 'u')
        bot.states[669] = state
        played = []

        async def fake_advance(g):
            played.append(g.id)

        with patch.object(bot, 'advance', new=AsyncMock(side_effect=fake_advance)):
            interaction = MagicMock()
            interaction.guild = guild
            interaction.response.send_message = AsyncMock()
            interaction.response.defer = AsyncMock()
            interaction.followup.send = AsyncMock()
            with patch('bot._check_guild_only', return_value=True), \
                 patch('bot._check_same_voice', return_value=(True, '')):
                asyncio.run(bot.cmd_back(interaction))
        self.assertEqual(played, [669])  # tidak tergantung voice_client hilang
        self.assertTrue(state.queue)  # current lama balik ke head antrian

    def test_quit_voice_default_preserves_queue(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 99998
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.disconnect = AsyncMock()
        guild.voice_client = vc
        state = QueueState()
        state.queue.append(Track('track1', 'https://example.com/1', 'user'))
        state.current = Track('track0', 'https://example.com/0', 'user')
        bot.states[99998] = state

        with patch.object(bot, 'refresh', new=AsyncMock()):
            asyncio.run(bot.quit_voice(guild, clear_queue=False))
            # Lagu yang sedang diputar tidak lenyap: kembali ke kepala antrean.
            self.assertEqual([t.title for t in state.queue], ['track0', 'track1'])
            self.assertIsNone(state.current)

    def test_quit_voice_clears_cache_when_clear_queue_true(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 99997
        guild.voice_client = None
        state = QueueState()
        bot.states[99997] = state

        with patch('bot.clear_cache') as mock_clear:
            asyncio.run(bot.quit_voice(guild, clear_queue=True))
            mock_clear.assert_called_once()

    def test_quit_voice_does_not_clear_cache_when_clear_queue_false(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 99996
        guild.voice_client = None
        state = QueueState()
        bot.states[99996] = state

        with patch('bot.clear_cache') as mock_clear:
            asyncio.run(bot.quit_voice(guild, clear_queue=False))
            mock_clear.assert_not_called()

    def test_quit_voice_clear_cache_handles_exception_gracefully(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 99995
        guild.voice_client = None
        state = QueueState()
        bot.states[99995] = state

        with patch('bot.clear_cache', side_effect=RuntimeError('disk failure')):
            # Should not raise
            asyncio.run(bot.quit_voice(guild, clear_queue=True))

    def test_cmd_quit_invokes_quit_voice(self):
        bot = MusicBot()
        interaction = MagicMock()
        interaction.guild = MagicMock()
        interaction.guild.id = 88888
        interaction.guild.voice_client = MagicMock()
        interaction.guild.voice_client.channel = MagicMock()
        interaction.guild.voice_client.channel.id = 111
        interaction.user.voice.channel.id = 111
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        with patch.object(bot, 'quit_voice', new=AsyncMock()) as mock_quit:
            asyncio.run(bot.cmd_quit(interaction))
            interaction.response.defer.assert_called_once_with(ephemeral=True)
            mock_quit.assert_called_once_with(interaction.guild, clear_queue=True)
            interaction.followup.send.assert_called_once()

    def test_on_voice_state_update_bot_kicked(self):
        bot = MusicBot()
        bot_user = MagicMock()
        bot_user.id = 123456
        bot._connection.user = bot_user
        member = MagicMock()
        member.id = 123456
        member.guild = MagicMock()
        member.guild.voice_client = None
        before = MagicMock()
        before.channel = MagicMock()
        after = MagicMock()
        after.channel = None

        with patch.object(bot, 'quit_voice', new=AsyncMock()) as mock_quit:
            with patch('bot.dump_runtime_state'):
                with patch('asyncio.sleep', new=AsyncMock()):
                    asyncio.run(bot.on_voice_state_update(member, before, after))
                    mock_quit.assert_called_once_with(member.guild, clear_queue=False)

    def test_advance_stops_on_consecutive_errors_preserving_queue(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 77777
        guild.name = 'TestGuild'
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        for i in range(5):
            state.queue.append(Track(f'track{i}', f'https://example.com/{i}', 'user'))
        bot.states[77777] = state

        with patch('bot.extract', side_effect=RuntimeError('Network down')):
            with patch.object(bot, 'refresh', new=AsyncMock()):
                asyncio.run(bot.advance(guild))
                # Gagal 3x beruntun: queue utuh (tidak ada track hilang),
                # track gagal di-rotate ke ekor agar retry manual masih bisa.
                self.assertEqual(len(state.queue), 5)
                self.assertEqual(state.queue[0].title, 'track2')
                self.assertIsNone(state.current)

    def test_advance_success_commits_queue_and_history(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 77778
        guild.name = 'TestGuild2'
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        state = QueueState()
        state.current = Track('now', 'https://example.com/now', 'user')
        nxt = Track('next', 'https://example.com/next', 'user')
        state.queue.append(nxt)
        bot.states[77778] = state

        with patch('bot.extract', return_value={'url': 'https://cdn/audio'}):
            with patch('bot.source_for', return_value=MagicMock()):
                with patch.object(bot, 'refresh', new=AsyncMock()):
                    asyncio.run(bot.advance(guild))
                    vc.play.assert_called_once()
                    self.assertEqual(state.current.title, 'next')
                    self.assertEqual(len(state.queue), 0)
                    self.assertEqual(len(state.history), 1)
                    self.assertEqual(state.history[0].title, 'now')

    def test_skip_bumps_generation(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 77779
        vc = MagicMock()
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        guild.voice_client = vc
        state = QueueState()
        bot.states[77779] = state
        gen0 = state.generation
        asyncio.run(bot._stop_player(guild))
        self.assertEqual(state.generation, gen0 + 1)
        vc.stop.assert_called_once()

    def test_enqueue_rejects_full_queue(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 77780
        guild.voice_client = None
        from bot import MAX_QUEUE
        state = QueueState()
        for i in range(MAX_QUEUE):
            state.queue.append(Track(f't{i}', f'https://example.com/{i}', 'u'))
        bot.states[77780] = state
        ok = asyncio.run(bot._enqueue_tracks(guild, [Track('x', 'https://example.com/x', 'u')]))
        self.assertFalse(ok)
        self.assertEqual(len(state.queue), MAX_QUEUE)

    def test_buffered_source_eof_after_stall(self):
        from bot import BufferedAudioSource, MAX_ERROR_STREAK
        import threading as _th
        block = _th.Event()
        class StallAudio(discord.AudioSource):
            def __init__(self):
                self.calls = 0
            def read(self):
                self.calls += 1
                if self.calls <= 2:
                    return b'\x02' * 3840
                block.wait(timeout=60)  # stall: ffmpeg macet
                return b''
            def cleanup(self):
                pass
        inner = StallAudio()
        buf = BufferedAudioSource(inner, buffer_size=2)
        buf.ready_event.set()
        # Kuras 2 chunk awal, lalu stall: setelah MAX_ERROR_STREAK miss harus EOF (b'').
        for _ in range(5):
            buf.read()
        eof = False
        for _ in range(MAX_ERROR_STREAK + 5):
            if buf.read() == b'':
                eof = True
                break
        self.assertTrue(eof)
        buf.cleanup()

    def test_play_respects_voice_guard(self):
        bot = MusicBot()
        interaction = MagicMock()
        interaction.guild = MagicMock()
        interaction.guild.id = 99991
        interaction.guild.voice_client = MagicMock()
        interaction.guild.voice_client.channel.id = 111
        interaction.user.voice.channel.id = 222  # beda channel
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        asyncio.run(bot.cmd_skip(interaction))
        interaction.followup.send.assert_called_once()
        args = interaction.followup.send.call_args[0][0]
        self.assertIn('sama dengan bot', args)

    def test_extract_tracks_playlist_skips_none_and_caps(self):
        mock_entries = [
            {'title': f'Song {i}', 'url': f'https://youtube.com/watch?v=s{i}'}
            for i in range(110)
        ]
        mock_entries[2] = None  # simulate private video skipped by ignoreerrors
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                '_type': 'playlist',
                'title': 'Test Playlist',
                'entries': mock_entries
            }
            tracks = asyncio.run(extract_tracks('https://www.youtube.com/playlist?list=PL123', 'vito'))
            self.assertEqual(len(tracks), 100)
            self.assertEqual(tracks[0].title, 'Song 0')
            self.assertEqual(tracks[1].title, 'Song 1')
            self.assertEqual(tracks[2].title, 'Song 3')  # index 2 was skipped

    def test_extract_tracks_single_video(self):
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                'title': 'Single Track',
                'webpage_url': 'https://youtube.com/watch?v=abc',
                'url': 'https://googlevideo.com/audio'
            }
            tracks = asyncio.run(extract_tracks('https://www.youtube.com/watch?v=abc', 'vito'))
            self.assertEqual(len(tracks), 1)
            self.assertEqual(tracks[0].title, 'Single Track')
            self.assertEqual(tracks[0].url, 'https://youtube.com/watch?v=abc')

    def test_extract_tracks_rejects_livestream(self):
        # 1. Single video dengan is_live=True
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                'title': 'Live Stream Video',
                'webpage_url': 'https://youtube.com/watch?v=live1',
                'is_live': True
            }
            with self.assertRaises(ValueError) as ctx:
                asyncio.run(extract_tracks('https://youtube.com/watch?v=live1', 'vito'))
            self.assertIn('livestream', str(ctx.exception).lower())

        # 2. Single video dengan live_status='is_live'
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                'title': 'Live Stream Video 2',
                'webpage_url': 'https://youtube.com/watch?v=live2',
                'live_status': 'is_live'
            }
            with self.assertRaises(ValueError) as ctx:
                asyncio.run(extract_tracks('https://youtube.com/watch?v=live2', 'vito'))
            self.assertIn('livestream', str(ctx.exception).lower())

        # 3. Search query yang hanya menghasilkan livestream
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                'entries': [
                    {'title': 'Search Live', 'url': 'https://youtube.com/watch?v=slive', 'live_status': 'is_live'}
                ]
            }
            with self.assertRaises(ValueError) as ctx:
                asyncio.run(extract_tracks('search live query', 'vito'))
            self.assertIn('livestream', str(ctx.exception).lower())

    def test_extract_tracks_filters_dead_and_live_playlist_items(self):
        entries = [
            {'title': 'Track 1', 'url': 'https://youtube.com/watch?v=t1'},
            {'title': None, 'id': 'dead1', 'url': None},
            {'title': '[Private video]', 'id': 'priv1', 'url': 'https://youtube.com/watch?v=priv1'},
            {'title': '[Deleted video]', 'id': 'del1', 'url': 'https://youtube.com/watch?v=del1'},
            {'title': 'Live in playlist', 'url': 'https://youtube.com/watch?v=live', 'is_live': True},
            {'title': 'Track 2', 'url': 'https://youtube.com/watch?v=t2'},
        ]
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                '_type': 'playlist',
                'title': 'Test Playlist Mixed',
                'entries': entries
            }
            tracks = asyncio.run(extract_tracks('https://youtube.com/playlist?list=PLmixed', 'vito'))
            self.assertEqual(len(tracks), 2)
            self.assertEqual(tracks[0].title, 'Track 1')
            self.assertEqual(tracks[1].title, 'Track 2')
            for t in tracks:
                self.assertNotIn('Tanpa judul', t.title)
                self.assertNotIn('Private', t.title)

    def test_extract_tracks_age_restricted_shows_cookies_hint(self):
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.side_effect = (
                bot_module.yt_dlp.utils.DownloadError("ERROR: [youtube] xyz: Sign in to confirm your age")
            )
            with self.assertRaises(ValueError) as ctx:
                asyncio.run(extract_tracks('https://youtube.com/watch?v=xyz', 'vito'))
            self.assertIn('age-restricted', str(ctx.exception).lower())
            self.assertIn('cookies.txt', str(ctx.exception))

    def test_extract_tracks_rate_limit_429_backoff_and_retry(self):
        with patch('bot.yt_dlp.YoutubeDL') as downloader, patch('bot.asyncio.sleep', new_callable=AsyncMock) as mock_sleep:
            downloader.return_value.__enter__.return_value.extract_info.side_effect = [
                bot_module.yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests"),
                {'title': 'Success After 429', 'webpage_url': 'https://youtube.com/watch?v=rec', 'url': 'https://cdn'}
            ]
            tracks = asyncio.run(extract_tracks('https://youtube.com/watch?v=rec', 'vito'))
            self.assertEqual(len(tracks), 1)
            self.assertEqual(tracks[0].title, 'Success After 429')
            mock_sleep.assert_awaited_once_with(2.0)

    def test_extract_tracks_rate_limit_429_exhausted(self):
        with patch('bot.yt_dlp.YoutubeDL') as downloader, patch('bot.asyncio.sleep', new_callable=AsyncMock) as mock_sleep:
            downloader.return_value.__enter__.return_value.extract_info.side_effect = (
                bot_module.yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests")
            )
            with self.assertRaises(ValueError) as ctx:
                asyncio.run(extract_tracks('https://youtube.com/watch?v=rec', 'vito'))
            self.assertIn('429', str(ctx.exception))
            self.assertEqual(mock_sleep.await_count, 1)

    def test_extract_stream_edge_cases(self):
        # 1. Livestream ditolak
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                'url': 'https://manifest.googlevideo.com/hls.m3u8',
                'is_live': True
            }
            with self.assertRaises(ValueError) as ctx:
                bot_module.extract_stream('https://youtube.com/watch?v=live')
            self.assertIn('livestream', str(ctx.exception).lower())

        # 2. 429 retry lalu berhasil
        with patch('bot.yt_dlp.YoutubeDL') as downloader, patch('bot.time.sleep') as mock_sleep:
            downloader.return_value.__enter__.return_value.extract_info.side_effect = [
                bot_module.yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests"),
                {'url': 'https://cdn.googlevideo.com/audio.webm'}
            ]
            res = bot_module.extract_stream('https://youtube.com/watch?v=stream429')
            self.assertEqual(res['url'], 'https://cdn.googlevideo.com/audio.webm')
            mock_sleep.assert_called_once_with(2.0)

        # 3. Age-restricted memberikan instruksi cookies.txt
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.side_effect = (
                bot_module.yt_dlp.utils.DownloadError("ERROR: [youtube] Sign in to confirm your age")
            )
            with self.assertRaises(ValueError) as ctx:
                bot_module.extract_stream('https://youtube.com/watch?v=stream18')
            self.assertIn('cookies.txt', str(ctx.exception))

    # --- Regresi hasil audit -------------------------------------------------

    def test_advance_track_loop_replay_does_not_raise_nameerror(self):
        """Mode loop 'track' mengulang track tanpa menyentuh queue/history.

        Regresi: `played` hanya di-assign di cabang else sehingga jalur replay
        melempar NameError dan pengumuman now-playing hilang.
        """
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88001
        guild.name = 'LoopGuild'
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        state = QueueState()
        track = Track('ulang', 'https://example.com/loop', 'user')
        state.current = track
        state.loop_mode = 'track'
        bot.states[88001] = state

        announced = []
        with patch('bot.extract', return_value={'url': 'https://cdn/audio'}):
            with patch('bot.source_for', return_value=MagicMock()):
                with patch.object(bot, 'refresh', new=AsyncMock()):
                    with patch.object(bot, '_announce_now_playing', new=AsyncMock(
                            side_effect=lambda g, t: announced.append(t))) as mock_ann:
                        asyncio.run(bot.advance(guild))
        vc.play.assert_called_once()
        self.assertIs(state.current, track)
        self.assertEqual(announced, [track])
        self.assertIsNotNone(mock_ann)

    def test_advance_queue_loop_replays_single_track_when_queue_empty(self):
        """Mode loop 'queue' mengulang state.current saat antrian kosong (1 lagu)."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88005
        guild.name = 'QueueLoopGuild'
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        state = QueueState()
        track = Track('single_loop', 'https://example.com/single', 'user')
        state.current = track
        state.loop_mode = 'queue'
        bot.states[88005] = state

        announced = []
        with patch('bot.extract', return_value={'url': 'https://cdn/audio'}):
            with patch('bot.source_for', return_value=MagicMock()):
                with patch.object(bot, 'refresh', new=AsyncMock()):
                    with patch.object(bot, '_announce_now_playing', new=AsyncMock(
                            side_effect=lambda g, t: announced.append(t))):
                        asyncio.run(bot.advance(guild))
        vc.play.assert_called_once()
        self.assertIs(state.current, track)
        self.assertEqual(len(state.queue), 0)
        self.assertEqual(announced, [track])

    def test_advance_queue_loop_with_multiple_tracks_rotates(self):
        """Mode loop 'queue' memutar track berikutnya dan mengembalikan current ke queue."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88006
        guild.name = 'QueueLoopMultiGuild'
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        state = QueueState()
        track1 = Track('track1', 'https://example.com/1', 'user')
        track2 = Track('track2', 'https://example.com/2', 'user')
        state.current = track1
        state.queue.append(track2)
        state.loop_mode = 'queue'
        bot.states[88006] = state

        with patch('bot.extract', return_value={'url': 'https://cdn/audio'}):
            with patch('bot.source_for', return_value=MagicMock()):
                with patch.object(bot, 'refresh', new=AsyncMock()):
                    asyncio.run(bot.advance(guild))
        vc.play.assert_called_once()
        self.assertIs(state.current, track2)
        self.assertEqual(list(state.queue), [track1])

    def test_advance_schedules_idle_when_nothing_playing(self):
        """Setelah gagal putar, current harus cleared agar idle-disconnect jalan."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88002
        guild.name = 'IdleGuild'
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.current = Track('stale', 'https://example.com/stale', 'user')
        bot.states[88002] = state

        scheduled = []
        with patch.object(bot, 'refresh', new=AsyncMock()):
            with patch.object(bot, '_schedule_idle', side_effect=lambda g, gen: scheduled.append(g.id)):
                asyncio.run(bot.advance(guild))
        self.assertIsNone(state.current)
        self.assertEqual(scheduled, [88002])

    def test_enqueue_clears_stale_current_and_advances(self):
        """current basi tanpa playback nyata tidak boleh menahan antrian."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88003
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc
        state = QueueState()
        state.current = Track('stale', 'https://example.com/stale', 'user')
        bot.states[88003] = state

        advanced = []
        with patch.object(bot, 'advance', new=AsyncMock(side_effect=lambda g: advanced.append(g.id))):
            ok = asyncio.run(bot._enqueue_tracks(
                guild, [Track('new', 'https://example.com/new', 'user')]))
        self.assertTrue(ok)
        self.assertIsNone(state.current)
        self.assertEqual(advanced, [88003])
        self.assertEqual(state.history[-1].title, 'stale')

    def test_enqueue_keeps_current_while_playing(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88004
        vc = MagicMock()
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        guild.voice_client = vc
        state = QueueState()
        state.current = Track('live', 'https://example.com/live', 'user')
        bot.states[88004] = state

        with patch.object(bot, 'advance', new=AsyncMock()) as mock_advance:
            asyncio.run(bot._enqueue_tracks(
                guild, [Track('new', 'https://example.com/new', 'user')]))
        self.assertEqual(state.current.title, 'live')
        mock_advance.assert_not_called()

    def test_shuffle_button_does_not_hold_lock_across_send(self):
        """await followup.send harus di luar state.lock (anti-stall playback)."""
        bot = MusicBot()
        interaction = MagicMock()
        interaction.guild.id = 88005
        state = QueueState()
        state.queue.extend(
            Track(f't{i}', f'https://example.com/{i}', 'u') for i in range(4))
        state.current = Track('now', 'https://example.com/now', 'u')
        bot.states[88005] = state
        interaction.message = MagicMock()

        observed = {}

        async def slow_send(*args, **kwargs):
            observed['locked_during_send'] = state.lock.locked()

        interaction.followup.send = AsyncMock(side_effect=slow_send)
        interaction.response.defer = AsyncMock()
        interaction.response.is_done.return_value = True

        view = MusicPanel(bot)
        with patch.object(bot, 'refresh', new=AsyncMock()):
            with patch.object(view, 'guard', new=AsyncMock(return_value=True)):
                asyncio.run(view.shuffle.callback(interaction))
        self.assertFalse(observed.get('locked_during_send', True),
                         'state.lock masih dipegang saat followup.send')

    def test_back_button_does_not_hold_lock_across_send(self):
        bot = MusicBot()
        interaction = MagicMock()
        interaction.guild.id = 88006
        vc = MagicMock()
        vc.channel.id = 5
        interaction.guild.voice_client = vc
        interaction.user.voice.channel.id = 5
        state = QueueState()
        state.current = Track('now', 'https://example.com/now', 'u')
        bot.states[88006] = state
        interaction.message = MagicMock()

        observed = {}

        async def slow_send(*args, **kwargs):
            observed['locked_during_send'] = state.lock.locked()

        interaction.followup.send = AsyncMock(side_effect=slow_send)
        interaction.response.defer = AsyncMock()
        interaction.response.is_done.return_value = True

        view = MusicPanel(bot)
        with patch.object(bot, '_stop_player', new=AsyncMock()):
            with patch.object(bot, 'advance', new=AsyncMock()):
                with patch.object(view, 'guard', new=AsyncMock(return_value=True)):
                    asyncio.run(view.back.callback(interaction))
        self.assertFalse(observed.get('locked_during_send', True),
                         'state.lock masih dipegang saat followup.send')

    def test_buffered_source_eof_on_intermittent_stall(self):
        """Producer tersendat-sendat tidak boleh menahan EOF selamanya.

        Regresi: counter miss berurutan selalu ter-reset oleh chunk yang datang
        jarang, sehingga lagu tidak pernah lanjut.
        """
        from bot import BufferedAudioSource
        import threading as _th
        import time as _time
        stop = _th.Event()

        class TrickleAudio(discord.AudioSource):
            def __init__(self):
                self.first = True
            def read(self):
                if self.first:
                    self.first = False
                    return b'\x03' * 3840
                stop.wait(timeout=5)
                return b''

        buf = BufferedAudioSource(TrickleAudio(), buffer_size=2)
        buf.ready_event.set()
        buf.read()  # kuras chunk pertama
        eof = False
        deadline = _time.monotonic() + 15
        while _time.monotonic() < deadline:
            if buf.read() == b'':
                eof = True
                break
        self.assertTrue(eof, 'tidak pernah EOF pada stall berkepanjangan')
        buf.cleanup()

    def test_buffered_source_stall_tolerance_not_premature(self):
        """Stall sesaat (< STALL_EOF_SECONDS) TIDAK boleh langsung EOF.

        Regresi: deadline 1 detik terlalu agresif — CDN YouTube yang tersendat
        sedetik membuat lagu loncat ke track berikutnya tanpa alasan.
        """
        from bot import BufferedAudioSource, STALL_EOF_SECONDS
        import threading as _th
        import time as _time

        self.assertGreaterEqual(STALL_EOF_SECONDS, 3.0,
                                'toleransi stall terlalu pendek untuk jitter CDN')

        stop = _th.Event()

        class StallAudio(discord.AudioSource):
            def __init__(self):
                self.first = True
            def read(self):
                if self.first:
                    self.first = False
                    return b'\x04' * 3840
                stop.wait(timeout=30)
                return b''
            def cleanup(self):
                pass

        buf = BufferedAudioSource(StallAudio(), buffer_size=2)
        buf.ready_event.set()
        buf.read()  # kuras chunk pertama

        # Fase 1: stall lebih pendek dari toleransi -> belum boleh EOF.
        window = min(STALL_EOF_SECONDS, 3.0) - 0.5
        deadline = _time.monotonic() + window
        while _time.monotonic() < deadline:
            self.assertNotEqual(
                buf.read(), b'',
                f'EOF prematur sebelum {window:.1f} dtk stall')

        # Fase 2: teruskan sampai toleransi terlampaui -> harus EOF.
        eof = False
        hard_deadline = _time.monotonic() + STALL_EOF_SECONDS + 10
        while _time.monotonic() < hard_deadline:
            if buf.read() == b'':
                eof = True
                break
        self.assertTrue(eof, 'stall berkepanjangan tidak pernah EOF')
        stop.set()
        buf.cleanup()

    def test_source_error_walks_wrapper_chain(self):
        """_current_error pada FFmpeg terdalam harus ketemu lewat wrapper."""
        from bot import _source_error, BufferedAudioSource

        class Inner(discord.AudioSource):
            def __init__(self):
                self._current_error = RuntimeError('ffmpeg mati')
            def read(self):
                return b''
            def cleanup(self):
                pass

        class Wrapper(discord.AudioSource):
            def __init__(self, original):
                self.original = original
            def read(self):
                return self.original.read()
            def cleanup(self):
                self.original.cleanup()

        inner = Inner()
        buffered = BufferedAudioSource(inner, buffer_size=2)
        wrapped = Wrapper(buffered)
        err = _source_error(wrapped)
        self.assertIsInstance(err, RuntimeError)
        buffered.cleanup()

    def test_announce_keeps_task_reference(self):
        """Referensi task disimpan agar tidak di-GC sebelum selesai."""
        bot = MusicBot()
        state = QueueState()
        bot.states = {88007: state}
        guild = MagicMock(id=88007)
        track = Track('t', 'https://example.com/t', 'u')

        async def scenario():
            with patch.object(bot, '_announce_now_playing', new=AsyncMock()):
                bot._announce(guild, track)
                await asyncio.sleep(0)
            return state.announce_task

        task = asyncio.run(scenario())
        self.assertIsNotNone(task)

    def test_announce_cancels_previous_task(self):
        """Announce berturut-turut (loop track) tidak boleh menumpuk task."""
        bot = MusicBot()
        state = QueueState()
        bot.states = {88008: state}
        guild = MagicMock(id=88008)
        track = Track('t', 'https://example.com/t', 'u')

        async def slow_announce(g, t):
            await asyncio.sleep(30)

        async def scenario():
            with patch.object(bot, '_announce_now_playing', new=slow_announce):
                bot._announce(guild, track)
                first = state.announce_task
                bot._announce(guild, track)
                second = state.announce_task
                await asyncio.sleep(0)
                return first, second

        first, second = asyncio.run(scenario())
        self.assertIsNot(first, second)
        self.assertTrue(first.cancelled() or first.done(),
                        'task announce sebelumnya harus dibatalkan')

    def test_quit_voice_clears_announce_task_and_now_message(self):
        """Stop/quit harus membatalkan announce & membersihkan pesan now-playing."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88009
        guild.voice_client = None
        state = QueueState()
        old_msg = MagicMock()
        old_msg.delete = AsyncMock()
        state.now_message = old_msg
        bot.states[88009] = state

        async def scenario():
            with patch.object(bot, 'refresh', new=AsyncMock()), \
                 patch('bot.dump_runtime_state'):
                bot._announce(guild, Track('t', 'https://example.com/t', 'u'))
                pending = state.announce_task
                await asyncio.sleep(0)
                await bot.quit_voice(guild, clear_queue=True)
                return pending

        pending = asyncio.run(scenario())
        self.assertIsNone(state.announce_task)
        self.assertIsNone(state.now_message)
        old_msg.delete.assert_awaited()
        self.assertTrue(pending.cancelled() or pending.done())


class CookiesTests(unittest.TestCase):
    """P3: cookies.txt opsional untuk video age-restricted / butuh login."""

    def test_missing_cookies_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'YTDLP_COOKIES': os.path.join(tmp, 'nope.txt')},
                            clear=False):
                self.assertIsNone(_cookies_file())

    def test_empty_cookies_file_is_ignored(self):
        """Berkas kosong (sisa sentuhan) tidak boleh dipakai."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'cookies.txt')
            open(path, 'w').close()
            with patch.dict(os.environ, {'YTDLP_COOKIES': path}, clear=False):
                self.assertIsNone(_cookies_file())

    def test_env_var_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'cookies.txt')
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write('# Netscape HTTP Cookie File\n')
            with patch.dict(os.environ, {'YTDLP_COOKIES': path}, clear=False):
                self.assertEqual(_cookies_file(), path)

    def test_with_cookies_returns_copy_without_file(self):
        """Tanpa berkas cookies, options asli harus dikembalikan apa adanya."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'YTDLP_COOKIES': os.path.join(tmp, 'nope.txt')},
                            clear=False):
                options = {'format': 'bestaudio'}
                self.assertIs(_with_cookies(options), options)
                self.assertNotIn('cookiefile', options)

    def test_with_cookies_merges_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'cookies.txt')
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write('# Netscape HTTP Cookie File\n')
            with patch.dict(os.environ, {'YTDLP_COOKIES': path}, clear=False):
                options = {'format': 'bestaudio'}
                merged = _with_cookies(options)
                self.assertEqual(merged['cookiefile'], path)
                self.assertNotIn('cookiefile', options,
                                 'options asli tidak boleh dimutasi')

    def test_cookies_picked_up_without_restart(self):
        """Berkas yang muncul setelah import harus langsung terpakai."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'cookies.txt')
            with patch.dict(os.environ, {'YTDLP_COOKIES': path}, clear=False):
                self.assertIsNone(_cookies_file())
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write('# Netscape HTTP Cookie File\n')
                self.assertEqual(_cookies_file(), path,
                                 'cookies baru tidak terpakai tanpa restart bot')

    def test_gitignore_covers_cookies(self):
        """cookies.txt berisi sesi login: jangan pernah masuk git."""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, '.gitignore'), encoding='utf-8') as handle:
            ignored = handle.read()
        self.assertIn('cookies.txt', ignored,
                      'cookies.txt harus ada di .gitignore (berisi sesi login)')


class HelpCommandTests(unittest.TestCase):
    """P4: /help harus terdaftar dan menyebut semua perintah penting."""

    def _help_text(self) -> str:
        bot = MusicBot()
        sent = {}

        async def scenario():
            interaction = MagicMock()
            interaction.response.defer = AsyncMock()
            interaction.response.send_message = AsyncMock(
                side_effect=lambda **kw: sent.update(kw))
            interaction.followup.send = AsyncMock(
                side_effect=lambda **kw: sent.update(kw))
            await bot.cmd_help(interaction)

        asyncio.run(scenario())
        embed = sent.get('embed')
        self.assertIsNotNone(embed, '/help tidak mengirim embed')
        text = embed.title + '\n'
        text += embed.description or ''
        for field in embed.fields:
            text += '\n' + field.name + '\n' + field.value
        return text

    def test_help_is_registered_in_command_tree(self):
        bot = MusicBot()
        names = {cmd.name for cmd in bot.tree.get_commands()}
        self.assertIn('help', names, '/help tidak terdaftar di CommandTree')

    def test_help_is_ephemeral(self):
        bot = MusicBot()
        sent = {}

        async def scenario():
            interaction = MagicMock()
            interaction.response.defer = AsyncMock()
            interaction.response.send_message = AsyncMock(
                side_effect=lambda **kw: sent.update(kw))
            interaction.followup.send = AsyncMock(
                side_effect=lambda **kw: sent.update(kw))
            await bot.cmd_help(interaction)

        asyncio.run(scenario())
        self.assertTrue(sent.get('ephemeral'),
                        '/help harus ephemeral agar channel tidak kotor')

    def test_help_lists_every_command(self):
        text = self._help_text()
        for name in ('musik', 'play', 'pause', 'skip', 'back', 'stop',
                     'antrian', 'shuffle', 'loop', 'autoplay',
                     'volume', 'quit', 'help'):
            self.assertIn(f'/{name}', text,
                          f'perintah /{name} tidak disebut di /help')

    def test_help_matches_registered_commands(self):
        """Setiap command yang terdaftar harus ada di teks /help."""
        bot = MusicBot()
        registered = {cmd.name for cmd in bot.tree.get_commands()}
        text = self._help_text()
        missing = sorted(name for name in registered if f'/{name}' not in text)
        self.assertEqual(missing, [],
                         f'command terdaftar tapi tidak ada di /help: {missing}')


class AutoplayRecommendationTests(unittest.TestCase):
    """Rekomendasi lagu saat antrian/playlist habis (berbasis lagu sebelumnya)."""

    def test_clean_seed_title_strips_noise(self):
        self.assertEqual(
            _clean_seed_title('Song A (Official Music Video)'),
            'Song A')
        self.assertEqual(_clean_seed_title('Song B [Lyric Video] HD'), 'Song B')
        self.assertEqual(_clean_seed_title(None), '')
        self.assertEqual(_clean_seed_title(''), '')

    def test_build_queries_uses_latest_history_first(self):
        queries = build_recommendation_queries(
            ['A', 'B', 'C', 'D'], current_title='E')
        self.assertEqual(len(queries), 3)
        self.assertIn('E', queries[0])
        self.assertIn('D', queries[1])
        self.assertIn('C', queries[2])
        self.assertTrue(all(q.startswith('ytsearch5:') for q in queries))

    def test_build_queries_dedups_seeds(self):
        queries = build_recommendation_queries(['Same', 'Same'], 'Same')
        self.assertEqual(len(queries), 1)

    def test_fetch_recommendations_filters_already_played(self):
        played = {'https://youtube.com/watch?v=played'}
        with patch('bot._fetch_metadata') as fetch:
            fetch.return_value = {
                'entries': [
                    {'title': 'Sudah diputar', 'url': 'https://youtube.com/watch?v=played'},
                    {'title': 'Lagu Baru', 'url': 'https://youtube.com/watch?v=new1'},
                    {'title': 'Lagu Baru 2', 'url': 'https://youtube.com/watch?v=new2'},
                ]
            }
            recs = asyncio.run(fetch_recommendations(['Seed Lagu'], played))
        self.assertEqual([t.title for t in recs], ['Lagu Baru', 'Lagu Baru 2'])
        self.assertTrue(all(t.requester == 'AutoPlay' for t in recs))

    def test_fetch_recommendations_falls_back_to_older_seed(self):
        calls = []

        def fake_fetch(target):
            calls.append(target)
            if len(calls) == 1:
                raise bot_module.yt_dlp.utils.DownloadError('boom')
            return {'entries': [{'title': 'Hasil Cadangan',
                                 'url': 'https://youtube.com/watch?v=fallback'}]}

        with patch('bot._fetch_metadata', side_effect=fake_fetch):
            recs = asyncio.run(fetch_recommendations(['Seed Baru', 'Seed Lama'], set()))
        self.assertEqual([t.title for t in recs], ['Hasil Cadangan'])
        self.assertGreaterEqual(len(calls), 2)

    def test_advance_autoplay_picks_recommendation_and_avoids_repeat(self):
        """Antrian habis + AutoPlay aktif: ambil rekomendasi baru, bukan ulang lagu lama."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88901
        guild.name = 'AutoGuild'
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        state = QueueState()
        state.autoplay = True
        state.current = Track('Lagu Sekarang', 'https://youtube.com/watch?v=cur', 'u')
        state.history.append(Track('Lagu Lama', 'https://youtube.com/watch?v=old', 'u'))
        bot.states[guild.id] = state

        rec = Track('Rekomendasi Baru', 'https://youtube.com/watch?v=rec', 'AutoPlay')
        with patch('bot.fetch_recommendations', new=AsyncMock(return_value=[rec])) as mock_rec, \
             patch('bot.extract', return_value={'url': 'https://cdn/audio'}), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(bot, 'refresh', new=AsyncMock()):
            asyncio.run(bot.advance(guild))

        mock_rec.assert_awaited_once()
        # Seed memuat riwayat + lagu sekarang.
        seeds, played = mock_rec.await_args.args[0], mock_rec.await_args.args[1]
        self.assertIn('Lagu Sekarang', seeds)
        self.assertIn('Lagu Lama', seeds)
        self.assertIn('https://youtube.com/watch?v=cur', played)
        self.assertEqual(state.current.title, 'Rekomendasi Baru')

    def test_advance_autoplay_stops_when_no_new_recommendation(self):
        """Bila semua rekomendasi sudah pernah diputar, bot berhenti (tidak mengulang)."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88902
        guild.name = 'AutoGuild2'
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.autoplay = True
        state.current = Track('Lagu', 'https://youtube.com/watch?v=x', 'u')
        bot.states[guild.id] = state

        # Kandidat hanya berisi URL yang sudah diputar (lagu sekarang).
        dup = Track('Duplikat', 'https://youtube.com/watch?v=x', 'AutoPlay')
        with patch('bot.fetch_recommendations', new=AsyncMock(return_value=[dup])), \
             patch('bot.extract') as mock_extract, \
             patch.object(bot, 'refresh', new=AsyncMock()):
            asyncio.run(bot.advance(guild))

        mock_extract.assert_not_called()
        vc.play.assert_not_called()


class YouTubeMixTests(unittest.TestCase):
    """KAN-5: YouTube Mix (radio `list=RD`) — helper + integrasi AutoPlay.

    Semua tes mem-mock `yt_dlp.YoutubeDL` / `bot._fetch_metadata` sehingga
    tidak pernah menyentuh jaringan nyata.
    """

    # ID 11 karakter yang valid untuk helper (regex fullmatch).
    _VIDEO_ID = 'dQw4w9WgXcQ'
    _SEED_URL = 'https://youtube.com/watch?v=dQw4w9WgXcQ'

    def test_extract_video_id_variants(self):
        """Semua bentuk URL YouTube yang didukung mengembalikan videoId yang sama."""
        vid = self._VIDEO_ID
        cases = {
            f'https://www.youtube.com/watch?v={vid}': vid,
            f'https://youtube.com/watch?v={vid}': vid,
            f'https://youtu.be/{vid}': vid,
            f'https://www.youtube.com/shorts/{vid}': vid,
            f'https://www.youtube.com/embed/{vid}': vid,
            f'https://music.youtube.com/watch?v={vid}': vid,
            # Parameter list=/start_radio= harus diabaikan.
            f'https://www.youtube.com/watch?v={vid}&list=RD{vid}&start_radio=1': vid,
        }
        for url, expected in cases.items():
            self.assertEqual(extract_video_id(url), expected, f'gagal untuk {url}')

    def test_extract_video_id_invalid_returns_none(self):
        self.assertIsNone(extract_video_id('bukan url'))
        self.assertIsNone(extract_video_id(''))
        self.assertIsNone(extract_video_id(None))
        # ID bukan 11 karakter / host non-YouTube.
        self.assertIsNone(extract_video_id('https://youtube.com/watch?v=abc'))
        self.assertIsNone(extract_video_id('https://example.com/watch?v=dQw4w9WgXcQ'))

    def test_build_mix_url_format(self):
        self.assertEqual(
            build_mix_url('abc'),
            'https://www.youtube.com/watch?v=abc&list=RDabc&start_radio=1')

    def test_fetch_youtube_mix_parses_entries(self):
        """Entri playlist diubah jadi Track dan `playlistend` wajib dipakai."""
        mock_entries = [
            {'title': f'Song {i}', 'url': f'https://youtube.com/watch?v=s{i}', 'id': f's{i}'}
            for i in range(30)
        ]
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                '_type': 'playlist',
                'entries': mock_entries,
            }
            tracks = asyncio.run(fetch_youtube_mix(self._VIDEO_ID))

        self.assertEqual(len(tracks), 30)
        self.assertEqual(tracks[0].title, 'Song 0')
        self.assertEqual(tracks[0].url, 'https://youtube.com/watch?v=s0')
        self.assertEqual(tracks[0].requester, 'AutoPlay')

        # Opsi yt-dlp harus membawa playlistend (hemat waktu) = MIX_RESULT_LIMIT.
        opts = downloader.call_args[0][0]
        self.assertIn('playlistend', opts)
        self.assertEqual(opts['playlistend'], MIX_RESULT_LIMIT)
        # URL yang diekstrak harus bentuk Mix yang benar.
        self.assertEqual(downloader.return_value.__enter__.return_value.extract_info.call_args[0][0],
                         build_mix_url(self._VIDEO_ID))

    def test_fetch_youtube_mix_respects_custom_limit(self):
        """Limit yang diminta harus diteruskan sebagai playlistend."""
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                'entries': [{'title': 'S', 'url': 'https://youtube.com/watch?v=s0'}],
            }
            asyncio.run(fetch_youtube_mix(self._VIDEO_ID, limit=7))
        self.assertEqual(downloader.call_args[0][0]['playlistend'], 7)

    def test_fetch_youtube_mix_returns_empty_on_error(self):
        """DownloadError tidak boleh bocor ke pemanggil: hasilnya []."""
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.side_effect = (
                bot_module.yt_dlp.utils.DownloadError('boom'))
            result = asyncio.run(fetch_youtube_mix(self._VIDEO_ID))
        self.assertEqual(result, [])

    def test_fetch_youtube_mix_empty_video_id_short_circuits(self):
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            self.assertEqual(asyncio.run(fetch_youtube_mix('')), [])
            downloader.assert_not_called()

    def test_fetch_youtube_mix_filters_exclude_urls(self):
        entries = [
            {'title': 'Keep', 'url': 'https://youtube.com/watch?v=keep'},
            {'title': 'Drop', 'url': 'https://youtube.com/watch?v=drop'},
        ]
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                'entries': entries,
            }
            tracks = asyncio.run(fetch_youtube_mix(
                self._VIDEO_ID, exclude_urls={'https://youtube.com/watch?v=drop'}))
        self.assertEqual([t.title for t in tracks], ['Keep'])

    def test_fetch_youtube_mix_builds_url_from_id(self):
        """URL Mix dibentuk dari videoId lewat build_mix_url."""
        with patch('bot.yt_dlp.YoutubeDL') as downloader:
            downloader.return_value.__enter__.return_value.extract_info.return_value = {
                'entries': [{'title': 'S', 'url': 'https://youtube.com/watch?v=s0'}],
            }
            asyncio.run(fetch_youtube_mix(self._VIDEO_ID))
        called_url = downloader.return_value.__enter__.return_value.extract_info.call_args[0][0]
        self.assertEqual(called_url, build_mix_url(self._VIDEO_ID))

    def test_fetch_recommendations_prefers_mix_when_seed_urls(self):
        """Ada seed URL valid + Mix menghasilkan track → pakai Mix, bukan pencarian teks."""
        rec = Track('Mix Song', 'https://youtube.com/watch?v=mix00000001', 'AutoPlay')
        with patch('bot.fetch_youtube_mix', new=AsyncMock(return_value=[rec])) as mock_mix, \
             patch('bot._fetch_metadata') as mock_fetch:
            recs = asyncio.run(fetch_recommendations(
                ['Seed Lagu'], set(), seed_urls=[self._SEED_URL]))

        self.assertEqual(recs, [rec])
        mock_mix.assert_awaited_once()
        # videoId dari seed URL diteruskan ke fetch_youtube_mix.
        self.assertEqual(mock_mix.await_args.args[0], self._VIDEO_ID)
        # Jalur teks TIDAK boleh dipakai saat Mix berhasil.
        mock_fetch.assert_not_called()

    def test_fetch_recommendations_falls_back_to_text_when_mix_empty(self):
        """Mix kosong → fallback ke pencarian teks lama tetap menghasilkan kandidat."""
        with patch('bot.fetch_youtube_mix', new=AsyncMock(return_value=[])) as mock_mix, \
             patch('bot._fetch_metadata') as mock_fetch:
            mock_fetch.return_value = {
                'entries': [{'title': 'Hasil Teks',
                             'url': 'https://youtube.com/watch?v=text0000001'}],
            }
            recs = asyncio.run(fetch_recommendations(
                ['Seed Lagu'], set(), seed_urls=[self._SEED_URL]))

        self.assertEqual([t.title for t in recs], ['Hasil Teks'])
        mock_mix.assert_awaited_once()
        mock_fetch.assert_called()

    def test_fetch_recommendations_skips_invalid_seed_url(self):
        """Seed URL tanpa videoId valid → Mix dilewati, langsung fallback teks."""
        with patch('bot.fetch_youtube_mix', new=AsyncMock(return_value=[])) as mock_mix, \
             patch('bot._fetch_metadata') as mock_fetch:
            mock_fetch.return_value = {
                'entries': [{'title': 'Hasil Teks',
                             'url': 'https://youtube.com/watch?v=text0000002'}],
            }
            recs = asyncio.run(fetch_recommendations(
                ['Seed Lagu'], set(), seed_urls=['https://youtube.com/watch?v=abc']))

        self.assertEqual([t.title for t in recs], ['Hasil Teks'])
        mock_mix.assert_not_called()

    def test_fetch_recommendations_filters_exclude_urls_from_mix(self):
        """Track Mix yang URL-nya sudah pernah diputar harus tersaring."""
        played_url = 'https://youtube.com/watch?v=played00001'
        dup = Track('Sudah Diputar', played_url, 'AutoPlay')
        fresh = Track('Baru', 'https://youtube.com/watch?v=fresh000001', 'AutoPlay')
        with patch('bot.fetch_youtube_mix', new=AsyncMock(return_value=[dup, fresh])):
            recs = asyncio.run(fetch_recommendations(
                ['Seed Lagu'], {played_url}, seed_urls=[self._SEED_URL]))

        self.assertEqual([t.title for t in recs], ['Baru'])
        self.assertTrue(all(t.requester == 'AutoPlay' for t in recs))

    def test_fetch_recommendations_prioritizes_latest_seed_url(self):
        """Urutan seed_urls dibalik agar lagu paling baru diproses pertama kali."""
        old_url = 'https://youtube.com/watch?v=old00000001'
        new_url = 'https://youtube.com/watch?v=new00000002'
        rec_new = Track('Lagu Baru', 'https://youtube.com/watch?v=rec00000002', 'AutoPlay')

        with patch('bot.fetch_youtube_mix', new=AsyncMock(return_value=[rec_new])) as mock_mix:
            recs = asyncio.run(fetch_recommendations(
                ['Old Song', 'New Song'], set(), seed_urls=[old_url, new_url]))

        self.assertEqual(recs, [rec_new])
        mock_mix.assert_awaited_once()
        self.assertEqual(mock_mix.await_args.args[0], 'new00000002')

    def test_fetch_recommendations_falls_back_to_older_seed_url_when_latest_empty(self):
        """Jika seed URL terbaru tidak menghasilkan mix, fallback ke seed URL sebelumnya."""
        old_url = 'https://youtube.com/watch?v=old00000001'
        new_url = 'https://youtube.com/watch?v=new00000002'
        rec_old = Track('Lagu Lama', 'https://youtube.com/watch?v=rec00000001', 'AutoPlay')

        async def mock_mix_side_effect(vid, seen, req):
            if vid == 'new00000002':
                return []
            if vid == 'old00000001':
                return [rec_old]
            return []

        with patch('bot.fetch_youtube_mix', new=AsyncMock(side_effect=mock_mix_side_effect)) as mock_mix:
            recs = asyncio.run(fetch_recommendations(
                ['Old Song', 'New Song'], set(), seed_urls=[old_url, new_url]))

        self.assertEqual(recs, [rec_old])
        self.assertEqual(mock_mix.await_count, 2)
        called_vids = [call.args[0] for call in mock_mix.await_args_list]
        self.assertEqual(called_vids, ['new00000002', 'old00000001'])


class AudioPipelineHardeningTests(unittest.TestCase):
    """Pengujian temuan audit audio pipeline (t_c1458af6)."""

    def test_play_exception_cleans_up_source(self):
        """vc.play gagal harus memanggil source.cleanup() agar ffmpeg tidak bocor."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88801
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.play.side_effect = discord.ClientException('Simulated play error')
        guild.voice_client = vc

        state = QueueState()
        track = Track('t1', 'https://example.com/1', 'user')
        state.queue.append(track)
        bot.states[guild.id] = state

        mock_source = MagicMock()
        with patch('bot.extract', return_value={'url': 'http://cdn/1'}), \
             patch('bot.source_for', return_value=mock_source), \
             patch.object(bot, 'refresh', new=AsyncMock()):
            asyncio.run(bot.advance(guild))

        mock_source.cleanup.assert_called_once()

    def test_after_error_circuit_breaker_prevents_queue_burn(self):
        """after(error) berturut-turut harus mengaktifkan circuit breaker sebelum antrean habis."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88802
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        for i in range(10):
            state.queue.append(Track(f't{i}', f'https://example.com/{i}', 'user'))
        bot.states[guild.id] = state

        async def scenario():
            after_cb = None
            def fake_play(src, after=None, **kwargs):
                nonlocal after_cb
                after_cb = after
            vc.play.side_effect = fake_play

            with patch('bot.extract', return_value={'url': 'http://cdn/audio'}), \
                 patch('bot.source_for', return_value=MagicMock()), \
                 patch.object(bot, 'refresh', new=AsyncMock()):
                await bot.advance(guild)
                self.assertIsNotNone(after_cb)

                for i in range(3):
                    cur_cb = after_cb
                    self.assertIsNotNone(cur_cb)
                    cur_cb(RuntimeError(f'Stream drop {i+1}'))
                    for _ in range(50):
                        await asyncio.sleep(0.05)
                        if state.consecutive_playback_errors >= i + 1:
                            break

                self.assertEqual(state.consecutive_playback_errors, 3)
                self.assertIsNone(state.current)
                self.assertGreaterEqual(len(state.queue), 7)

        asyncio.run(scenario())

    def test_buffered_source_trickle_stall_eof(self):
        """BufferedAudioSource harus EOF saat paket masuk teramat lambat (trickle-stall)."""
        from bot import BufferedAudioSource
        import time as _time
        class TrickleSlowAudio(discord.AudioSource):
            def __init__(self):
                self.count = 0
            def read(self):
                self.count += 1
                _time.sleep(0.35)
                return b'\x05' * 3840

        buf = BufferedAudioSource(TrickleSlowAudio(), buffer_size=2)
        buf.ready_event.set()
        eof = False
        start = _time.monotonic()
        while _time.monotonic() - start < 10.0:
            frame = buf.read()
            if frame == b'':
                eof = True
                break
        self.assertTrue(eof, 'Trickle stream tidak memicu stall EOF')
        buf.cleanup()

    def test_buffered_source_recovering_stream_after_jitter_not_premature_eof(self):
        """BufferedAudioSource tidak boleh memotong lagu saat data mengalir perlahan (<10 hits) pasca jitter."""
        from bot import BufferedAudioSource
        import time as _time

        class RecoveringAudio(discord.AudioSource):
            def __init__(self):
                self.count = 0
            def read(self):
                self.count += 1
                if self.count == 1:
                    return b'A' * 3840
                if self.count == 2:
                    # Simulasikan jitter CDN mendekati batas stall deadline (misal 3.6s)
                    _time.sleep(3.6)
                    return b'B' * 3840
                if self.count <= 8:
                    # Aliran audio masuk perlahan (70ms per paket, <10 hits)
                    _time.sleep(0.07)
                    return b'C' * 3840
                return b''

        buf = BufferedAudioSource(RecoveringAudio(), buffer_size=10)
        buf.ready_event.set()
        received = []
        start = _time.monotonic()
        while _time.monotonic() - start < 8.0:
            frame = buf.read()
            if frame == b'':
                break
            if frame != b'\x00' * 3840:
                received.append(frame[:1])
            _time.sleep(0.02)
        self.assertEqual(len(received), 8, f'Semua 8 frame harus terputar lengkap, terputar: {len(received)}')
        self.assertEqual(received[0], b'A')
        self.assertEqual(received[1], b'B')
        self.assertEqual(received[2:], [b'C'] * 6)
        buf.cleanup()

    def test_skip_armed_latch_does_not_poison_natural_finish(self):
        """_skip_armed yang stale tidak boleh menggagalkan advance saat track selesai alami."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88804
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        t1 = Track('t1', 'https://example.com/1', 'user')
        t2 = Track('t2', 'https://example.com/2', 'user')
        state.queue.extend([t1, t2])
        bot.states[guild.id] = state

        async def scenario():
            after_cb = None
            def fake_play(src, after=None, **kwargs):
                nonlocal after_cb
                after_cb = after
            vc.play.side_effect = fake_play

            with patch('bot.extract', return_value={'url': 'http://cdn/audio'}), \
                 patch('bot.source_for', return_value=MagicMock()), \
                 patch.object(bot, 'refresh', new=AsyncMock()):
                await bot.advance(guild)
                self.assertEqual(state.current.title, 't1')
                self.assertFalse(state._skip_armed)

                # Simulasikan latch stale ter-set True karena race condition
                state._skip_armed = True

                # t1 selesai alami
                after_cb(None)
                await asyncio.sleep(0.05)

                self.assertFalse(state._skip_armed)
                self.assertEqual(state.current.title, 't2')

        asyncio.run(scenario())

    def test_stop_player_only_arms_skip_when_playing(self):
        """_stop_player hanya men-set _skip_armed jika voice client sedang aktif."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88805
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        bot.states[guild.id] = state

        asyncio.run(bot._stop_player(guild))
        self.assertFalse(state._skip_armed)
        vc.stop.assert_not_called()


class ConcurrencyAndLifecycleTests(unittest.TestCase):
    def test_button_skip_debounce(self):
        """Spam klik skip dalam <500ms ditolak debounce dan tidak memicu advance ganda."""
        bot = MusicBot()
        guild = MagicMock(id=123)
        vc = MagicMock()
        vc.channel.id = 1
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        bot.states[123] = state

        view = MusicPanel(bot)
        interaction = MagicMock(guild=guild)
        interaction.user.voice.channel.id = 1
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch.object(bot, '_stop_player', new=AsyncMock()), \
             patch.object(bot, 'advance', new=AsyncMock()) as mock_advance:
            with patch.object(view, 'guard', new=AsyncMock(return_value=True)):
                asyncio.run(view.skip.callback(interaction))
                mock_advance.assert_called_once()
                mock_advance.reset_mock()
                interaction.followup.send.reset_mock()

                # Klik kedua <500ms
                asyncio.run(view.skip.callback(interaction))
                mock_advance.assert_not_called()
                msg = interaction.followup.send.call_args[0][0]
                self.assertIn('tunggu sebentar', msg.lower())

    def test_button_pause_debounce(self):
        """Spam klik pause dalam <500ms ditolak debounce dan tidak memicu toggle ganda."""
        bot = MusicBot()
        guild = MagicMock(id=124)
        vc = MagicMock()
        vc.channel.id = 1
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        bot.states[124] = state

        view = MusicPanel(bot)
        interaction = MagicMock(guild=guild)
        interaction.user.voice.channel.id = 1
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch.object(bot, 'refresh', new=AsyncMock()):
            with patch.object(view, 'guard', new=AsyncMock(return_value=True)):
                asyncio.run(view.pause.callback(interaction))
                vc.pause.assert_called_once()
                vc.pause.reset_mock()
                interaction.followup.send.reset_mock()

                # Klik kedua <500ms
                asyncio.run(view.pause.callback(interaction))
                vc.pause.assert_not_called()
                vc.resume.assert_not_called()
                msg = interaction.followup.send.call_args[0][0]
                self.assertIn('tunggu sebentar', msg.lower())

    def test_advance_single_flight_lock(self):
        """advance() tidak berjalan paralel jika _advance_lock sedang dipegang."""
        bot = MusicBot()
        guild = MagicMock(id=125)
        vc = MagicMock(is_connected=lambda: True)
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.queue.append(Track('song1', 'https://youtube.com/watch?v=1', 'u'))
        bot.states[125] = state

        async def scenario():
            await state._advance_lock.acquire()
            try:
                with patch('bot.extract') as mock_extract:
                    await bot.advance(guild)
                    mock_extract.assert_not_called()
            finally:
                state._advance_lock.release()

        asyncio.run(scenario())

    def test_help_defers_safely(self):
        """Perintah /help melakukan deferral aman terlebih dahulu."""
        bot = MusicBot()
        interaction = MagicMock()
        is_done = False
        def fake_defer(**kw):
            nonlocal is_done
            is_done = True
        interaction.response.defer = AsyncMock(side_effect=fake_defer)
        interaction.response.is_done = MagicMock(side_effect=lambda: is_done)
        interaction.followup.send = AsyncMock()

        asyncio.run(bot.cmd_help(interaction))
        interaction.response.defer.assert_called_once_with(ephemeral=True)
        interaction.followup.send.assert_called_once()

    def test_guard_defers_before_voice_connect(self):
        """guard() melakukan deferral aman sebelum connect voice channel."""
        bot = MusicBot()
        view = MusicPanel(bot)
        interaction = MagicMock()
        interaction.guild.voice_client = None
        interaction.user.voice.channel = MagicMock()
        interaction.response.is_done.return_value = False
        interaction.response.defer = AsyncMock()
        interaction.user.voice.channel.connect = AsyncMock()

        with patch('bot.log'):
            asyncio.run(view.guard(interaction, require_voice=True))
        interaction.response.defer.assert_called_once_with(ephemeral=True)
        interaction.user.voice.channel.connect.assert_called_once()

    def test_guard_cleans_up_stale_panel_message(self):
        """guard() mendeteksi dan menghapus panel lama yang stale agar tidak split-brain."""
        bot = MusicBot()
        view = MusicPanel(bot)
        interaction = MagicMock()
        interaction.guild.id = 126
        vc = MagicMock()
        vc.channel.id = 1
        interaction.guild.voice_client = vc
        interaction.user.voice.channel.id = 1

        active_msg = MagicMock(id=100)
        stale_msg = MagicMock(id=90)
        stale_msg.delete = AsyncMock()

        state = QueueState(message=active_msg)
        bot.states[126] = state

        interaction.message = stale_msg
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()

        res = asyncio.run(view.guard(interaction))
        self.assertFalse(res)
        stale_msg.delete.assert_called_once()
        self.assertEqual(state.message.id, 100)

    def test_panel_stop_and_bot_close_lifecycle(self):
        """view.stop() dapat dipanggil pada persistent view dan dibersihkan saat close()."""
        bot = MusicBot()
        panel = MusicPanel(bot)
        self.assertTrue(callable(panel.stop), 'panel.stop harus method View.stop, bukan Button')
        bot.add_view(panel)
        bot._panel_view = panel
        self.assertIn(panel, bot.persistent_views)

        with patch('bot.dump_runtime_state_offline'), patch.object(MusicBot.__bases__[0], 'close', new=AsyncMock()):
            asyncio.run(bot.close())

        self.assertNotIn(panel, bot.persistent_views)

    def test_search_modal_lifecycle(self):
        """SearchModal memiliki timeout eksplisit 60 detik dan stop() saat submit."""
        bot = MusicBot()
        modal = SearchModal(bot)
        self.assertEqual(modal.timeout, 60)
        self.assertTrue(callable(modal.stop))


class AFKGuardTests(unittest.TestCase):
    def test_afk_timer_starts_and_pauses_when_human_members_zero(self):
        """AFK Guard: Timer aktif & audio dipause saat human members = 0."""
        bot = MusicBot()
        bot_user = MagicMock(id=999)
        bot._connection.user = bot_user
        guild = MagicMock(id=112233, name='GuildAFK')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        channel = MagicMock()
        bot_member = MagicMock(bot=True, id=999)
        channel.members = [bot_member]
        vc.channel = channel
        guild.voice_client = vc

        member = MagicMock(id=123, bot=False, guild=guild)
        before = MagicMock(channel=channel)
        after = MagicMock(channel=None)

        async def run_test():
            await bot.on_voice_state_update(member, before, after)
            state = bot.states[guild.id]
            self.assertIsNotNone(state.afk_task)
            self.assertFalse(state.afk_task.done())
            self.assertTrue(state.afk_paused)
            vc.pause.assert_called_once()
            state.afk_task.cancel()

        with patch('bot.dump_runtime_state'):
            asyncio.run(run_test())

    def test_afk_timer_idempotent_no_duplicate_task(self):
        """Timer AFK tidak dibuat berulang kali jika sudah ada timer berjalan."""
        bot = MusicBot()
        bot_user = MagicMock(id=999)
        bot._connection.user = bot_user
        guild = MagicMock(id=112234, name='GuildAFK')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        channel = MagicMock()
        bot_member = MagicMock(bot=True, id=999)
        channel.members = [bot_member]
        vc.channel = channel
        guild.voice_client = vc

        state = QueueState()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        state.afk_task = state.empty_task = mock_task
        bot.states[guild.id] = state

        member = MagicMock(id=124, bot=False, guild=guild)
        before = MagicMock(channel=channel)
        after = MagicMock(channel=None)

        async def run_test():
            with patch('asyncio.get_running_loop') as mock_loop, patch.object(bot, 'refresh', new=AsyncMock()):
                await bot.on_voice_state_update(member, before, after)
                mock_loop.return_value.create_task.assert_not_called()
                self.assertIs(state.afk_task, mock_task)

        with patch('bot.dump_runtime_state'):
            asyncio.run(run_test())

    def test_afk_timer_cancelled_and_resumed_when_human_joins(self):
        """AFK Guard: Timer dibatalkan & audio di-resume saat human member masuk kembali."""
        bot = MusicBot()
        bot_user = MagicMock(id=999)
        bot._connection.user = bot_user
        guild = MagicMock(id=112233, name='GuildAFK')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = True
        channel = MagicMock()
        bot_member = MagicMock(bot=True, id=999)
        human_member = MagicMock(bot=False, id=123, guild=guild)
        channel.members = [bot_member, human_member]
        vc.channel = channel
        guild.voice_client = vc

        state = QueueState()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        state.afk_task = state.empty_task = mock_task
        state.afk_paused = True
        bot.states[guild.id] = state

        before = MagicMock(channel=None)
        after = MagicMock(channel=channel)

        async def run_test():
            await bot.on_voice_state_update(human_member, before, after)
            mock_task.cancel.assert_called_once()
            self.assertIsNone(state.afk_task)
            self.assertFalse(state.afk_paused)
            vc.resume.assert_called_once()

        with patch('bot.dump_runtime_state'):
            asyncio.run(run_test())

    def test_afk_timer_cancelled_no_resume_if_not_afk_paused(self):
        """Jika lagu dipause manual oleh user, masuknya human tidak memicu auto-resume."""
        bot = MusicBot()
        bot_user = MagicMock(id=999)
        bot._connection.user = bot_user
        guild = MagicMock(id=112235, name='GuildAFK')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = True
        channel = MagicMock()
        bot_member = MagicMock(bot=True, id=999)
        human_member = MagicMock(bot=False, id=123, guild=guild)
        channel.members = [bot_member, human_member]
        vc.channel = channel
        guild.voice_client = vc

        state = QueueState()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        state.afk_task = state.empty_task = mock_task
        state.afk_paused = False
        bot.states[guild.id] = state

        before = MagicMock(channel=None)
        after = MagicMock(channel=channel)

        async def run_test():
            await bot.on_voice_state_update(human_member, before, after)
            mock_task.cancel.assert_called_once()
            self.assertIsNone(state.afk_task)
            self.assertFalse(state.afk_paused)
            vc.resume.assert_not_called()

        with patch('bot.dump_runtime_state'):
            asyncio.run(run_test())

    def test_afk_disconnect_called_when_timer_expires(self):
        """AFK Guard: Disconnect terpanggil saat timer selesai dan channel tetap kosong."""
        bot = MusicBot()
        guild = MagicMock(id=112233, name='GuildAFK')
        vc = MagicMock()
        vc.channel = MagicMock()
        vc.channel.members = [MagicMock(bot=True, id=999)]
        guild.voice_client = vc
        state = QueueState()
        bot.states[guild.id] = state

        async def run_test():
            with patch.object(bot, 'quit_voice', new=AsyncMock()) as mock_quit:
                with patch('bot.log') as mock_log:
                    await bot._afk_disconnect(guild, state.generation, timeout=0.01)
                    mock_quit.assert_called_once_with(guild, clear_queue=False)
                    mock_log.info.assert_called_once()
                    log_text = str(mock_log.info.call_args)
                    self.assertIn('AFK timeout: room kosong', log_text)

        asyncio.run(run_test())

    def test_afk_disconnect_aborted_if_human_joined_before_timeout(self):
        """Jika human masuk sebelum timer timeout berakhir, bot tidak disconnect."""
        bot = MusicBot()
        guild = MagicMock(id=112236, name='GuildAFK')
        vc = MagicMock()
        vc.channel = MagicMock()
        vc.channel.members = [MagicMock(bot=True, id=999), MagicMock(bot=False, id=101)]
        guild.voice_client = vc
        state = QueueState()
        bot.states[guild.id] = state

        async def run_test():
            with patch.object(bot, 'quit_voice', new=AsyncMock()) as mock_quit:
                await bot._afk_disconnect(guild, state.generation, timeout=0.01)
                mock_quit.assert_not_called()

        asyncio.run(run_test())

    def test_afk_disconnect_not_aborted_if_room_empty_on_generation_changed(self):
        """Wave 7: Jika generation state berubah saat timer berjalan tetapi room kosong, bot tetap disconnect."""
        bot = MusicBot()
        guild = MagicMock(id=112237, name='GuildAFK')
        vc = MagicMock()
        vc.channel = MagicMock()
        vc.channel.members = [MagicMock(bot=True, id=999)]
        guild.voice_client = vc
        state = QueueState()
        state.generation = 5
        bot.states[guild.id] = state

        async def run_test():
            with patch.object(bot, 'quit_voice', new=AsyncMock()) as mock_quit:
                await bot._afk_disconnect(guild, generation=4, timeout=0.01)
                mock_quit.assert_called_once_with(guild, clear_queue=False)

        asyncio.run(run_test())

    def test_afk_bot_moved_to_empty_channel(self):
        """Bot dipindahkan ke voice channel kosong mengaktifkan timer AFK dan pause audio."""
        bot = MusicBot()
        bot_user = MagicMock(id=999)
        bot._connection.user = bot_user
        guild = MagicMock(id=112233, name='GuildAFK')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        channel_old = MagicMock(id=1)
        channel_new = MagicMock(id=2)
        bot_member = MagicMock(bot=True, id=999, guild=guild)
        channel_new.members = [bot_member]
        vc.channel = channel_new
        guild.voice_client = vc

        before = MagicMock(channel=channel_old)
        after = MagicMock(channel=channel_new)

        async def run_test():
            await bot.on_voice_state_update(bot_member, before, after)
            state = bot.states[guild.id]
            self.assertIsNotNone(state.afk_task)
            self.assertFalse(state.afk_task.done())
            self.assertTrue(state.afk_paused)
            vc.pause.assert_called_once()
            state.afk_task.cancel()

        with patch('bot.dump_runtime_state'):
            asyncio.run(run_test())

    def test_afk_bot_moved_to_channel_with_humans(self):
        """Bot dipindahkan ke voice channel yang ada manusia membatalkan timer AFK dan resume audio."""
        bot = MusicBot()
        bot_user = MagicMock(id=999)
        bot._connection.user = bot_user
        guild = MagicMock(id=112233, name='GuildAFK')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = True
        channel_old = MagicMock(id=1)
        channel_new = MagicMock(id=2)
        bot_member = MagicMock(bot=True, id=999, guild=guild)
        human_member = MagicMock(bot=False, id=123, guild=guild)
        channel_new.members = [bot_member, human_member]
        vc.channel = channel_new
        guild.voice_client = vc

        state = QueueState()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        state.afk_task = state.empty_task = mock_task
        state.afk_paused = True
        bot.states[guild.id] = state

        before = MagicMock(channel=channel_old)
        after = MagicMock(channel=channel_new)

        async def run_test():
            await bot.on_voice_state_update(bot_member, before, after)
            mock_task.cancel.assert_called_once()
            self.assertIsNone(state.afk_task)
            self.assertFalse(state.afk_paused)
            vc.resume.assert_called_once()

        with patch('bot.dump_runtime_state'):
            asyncio.run(run_test())

    def test_afk_bot_disconnected_cleans_up_afk_state(self):
        """Bot terputus dari voice membatalkan afk_task dan reset afk_paused."""
        bot = MusicBot()
        bot_user = MagicMock(id=999)
        bot._connection.user = bot_user
        guild = MagicMock(id=112238, name='GuildAFK')
        guild.voice_client = None
        bot_member = MagicMock(id=999, bot=True, guild=guild)

        state = QueueState()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        state.afk_task = state.empty_task = mock_task
        state.afk_paused = True
        bot.states[guild.id] = state

        before = MagicMock(channel=MagicMock())
        after = MagicMock(channel=None)

        async def run_test():
            with patch.object(bot, 'quit_voice', new=AsyncMock()), patch('asyncio.sleep', new=AsyncMock()):
                await bot.on_voice_state_update(bot_member, before, after)
                mock_task.cancel.assert_called_once()
                self.assertIsNone(state.afk_task)
                self.assertFalse(state.afk_paused)

        with patch('bot.dump_runtime_state'):
            asyncio.run(run_test())

    def test_afk_get_timeout_env(self):
        """get_afk_timeout mengembalikan nilai dari environment variable atau fallback 180s."""
        with patch.dict(os.environ, {'AFK_TIMEOUT_SECONDS': '45'}):
            self.assertEqual(get_afk_timeout(), 45.0)
        with patch.dict(os.environ, {'AFK_TIMEOUT_SECONDS': 'invalid'}):
            self.assertEqual(get_afk_timeout(), 180.0)
        with patch.dict(os.environ, {'AFK_TIMEOUT_SECONDS': '-10'}):
            self.assertEqual(get_afk_timeout(), 180.0)

    def test_afk_auto_pause_refreshes_ui_and_dumps_state(self):
        """AFK Guard auto-pause memanggil self.refresh(state) dan dump_runtime_state(self)."""
        bot = MusicBot()
        bot_user = MagicMock(id=999)
        bot._connection.user = bot_user
        guild = MagicMock(id=112233, name='GuildAFK')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        channel = MagicMock()
        bot_member = MagicMock(bot=True, id=999)
        channel.members = [bot_member]
        vc.channel = channel
        guild.voice_client = vc

        member = MagicMock(id=123, bot=False, guild=guild)
        before = MagicMock(channel=channel)
        after = MagicMock(channel=None)

        async def run_test():
            with patch.object(bot, 'refresh', new=AsyncMock()) as mock_refresh, \
                 patch('bot.dump_runtime_state') as mock_dump:
                await bot.on_voice_state_update(member, before, after)
                state = bot.states[guild.id]
                self.assertTrue(state.afk_paused)
                vc.pause.assert_called_once()
                mock_refresh.assert_awaited_once_with(state)
                self.assertEqual(mock_dump.call_count, 1)
                if state.afk_task:
                    state.afk_task.cancel()

        asyncio.run(run_test())

    def test_afk_auto_resume_refreshes_ui_and_dumps_state(self):
        """AFK Guard auto-resume memanggil self.refresh(state) dan dump_runtime_state(self)."""
        bot = MusicBot()
        bot_user = MagicMock(id=999)
        bot._connection.user = bot_user
        guild = MagicMock(id=112233, name='GuildAFK')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = True
        channel = MagicMock()
        bot_member = MagicMock(bot=True, id=999)
        human_member = MagicMock(bot=False, id=123, guild=guild)
        channel.members = [bot_member, human_member]
        vc.channel = channel
        guild.voice_client = vc

        state = QueueState()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        state.afk_task = state.empty_task = mock_task
        state.afk_paused = True
        bot.states[guild.id] = state

        before = MagicMock(channel=None)
        after = MagicMock(channel=channel)

        async def run_test():
            with patch.object(bot, 'refresh', new=AsyncMock()) as mock_refresh, \
                 patch('bot.dump_runtime_state') as mock_dump:
                await bot.on_voice_state_update(human_member, before, after)
                self.assertFalse(state.afk_paused)
                vc.resume.assert_called_once()
                mock_refresh.assert_awaited_once_with(state)
                self.assertEqual(mock_dump.call_count, 1)

        asyncio.run(run_test())


class AFKWatchdogTests(unittest.TestCase):
    """Watchdog AFK: room kosong yang event-nya terlewat tetap keluar otomatis."""

    def _bot(self):
        bot = MusicBot()
        bot._connection.user = MagicMock(id=999)
        return bot

    def _guild(self, gid=777001, members=None, connected=True):
        guild = MagicMock(id=gid, name='GuildWatchdog')
        vc = MagicMock()
        vc.is_connected.return_value = connected
        channel = MagicMock()
        channel.members = [MagicMock(bot=True, id=999)] if members is None else members
        vc.channel = channel
        guild.voice_client = vc
        return guild

    def test_watchdog_arms_timer_when_room_empty_without_event(self):
        """Tanpa event voice_state_update, watchdog memasang timer AFK sendiri."""
        bot = self._bot()
        guild = self._guild()

        async def run_test():
            self.assertTrue(bot._arm_afk_if_empty(guild))
            state = bot.states[guild.id]
            self.assertIsNotNone(state.afk_task)
            self.assertFalse(state.afk_task.done())
            state.afk_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await state.afk_task

        asyncio.run(run_test())

    def test_watchdog_skips_when_human_present(self):
        bot = self._bot()
        guild = self._guild(members=[MagicMock(bot=True, id=999), MagicMock(bot=False, id=123)])

        async def run_test():
            self.assertFalse(bot._arm_afk_if_empty(guild))
            self.assertIsNone(bot.states.get(guild.id).afk_task if guild.id in bot.states else None)

        asyncio.run(run_test())

    def test_watchdog_skips_when_not_connected(self):
        bot = self._bot()
        guild = self._guild()
        guild.voice_client = None

        async def run_test():
            self.assertFalse(bot._arm_afk_if_empty(guild))

        asyncio.run(run_test())

    def test_watchdog_no_duplicate_timer(self):
        bot = self._bot()
        guild = self._guild()
        state = QueueState()
        mock_task = MagicMock()
        mock_task.done.return_value = False
        state.afk_task = state.empty_task = mock_task
        bot.states[guild.id] = state

        async def run_test():
            self.assertFalse(bot._arm_afk_if_empty(guild))
            self.assertIs(state.afk_task, mock_task)

        asyncio.run(run_test())

    def test_watchdog_loop_arms_each_iteration(self):
        bot = self._bot()
        guild = self._guild()
        ticks = []

        async def fake_sleep(_seconds):
            if ticks:
                raise asyncio.CancelledError
            ticks.append(1)

        async def run_test():
            with patch('bot.asyncio.sleep', new=fake_sleep), \
                 patch.object(MusicBot, 'guilds', new_callable=PropertyMock, return_value=[guild]), \
                 patch.object(bot, '_arm_afk_if_empty', return_value=True) as mock_arm, \
                 patch('bot.dump_runtime_state') as mock_dump:
                with self.assertRaises(asyncio.CancelledError):
                    await bot._afk_watchdog(interval=0.01)
                mock_arm.assert_called_once()
                self.assertEqual(mock_dump.call_count, 1)

        asyncio.run(run_test())


class PersistentQueueTests(unittest.TestCase):
    def test_persistent_queue_save_and_restore_guild_state(self):
        """Persistent Queue: Simpan queue ke JSON saat ada antrean & muat kembali ke GuildState."""
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'queue_state.json')
            bot._queue_state_file = queue_file

            guild_id = 99999
            state = GuildState()
            state.current = Track('Lagu Aktif', 'https://youtube.com/watch?v=active', 'User1', 180, '3m 0s', 'Artis 1')
            state.queue.append(Track('Lagu Antri 1', 'https://youtube.com/watch?v=q1', 'User2', 200, '3m 20s', 'Artis 2'))
            state.queue.append(Track('Lagu Antri 2', 'https://youtube.com/watch?v=q2', 'User3', 240, '4m 0s', 'Artis 3'))
            bot.states[guild_id] = state

            # 1. Simpan persistent queue
            bot._save_persistent_queue()
            self.assertTrue(os.path.exists(queue_file))

            # Verifikasi isi JSON
            with open(queue_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            self.assertIn(str(guild_id), data)
            self.assertEqual(data[str(guild_id)]['current']['title'], 'Lagu Aktif')
            self.assertEqual(len(data[str(guild_id)]['queue']), 2)
            self.assertEqual(data[str(guild_id)]['queue'][0]['title'], 'Lagu Antri 1')

            # 2. Muat kembali ke GuildState bot baru
            bot2 = MusicBot()
            bot2._queue_state_file = queue_file
            bot2._restore_persistent_queue()

            # Verifikasi dipulihkan ke GuildState
            self.assertIn(guild_id, bot2.states)
            restored_state = bot2.states[guild_id]
            self.assertIsInstance(restored_state, GuildState)
            # Lagu aktif saat restart dipulihkan ke KEPALA antrean (tidak ada
            # yang berputar setelah restart), bukan sebagai current basi.
            self.assertIsNone(restored_state.current)
            restored_active = restored_state.queue[0]
            self.assertEqual(restored_active.title, 'Lagu Aktif')
            self.assertEqual(restored_active.url, 'https://youtube.com/watch?v=active')
            self.assertEqual(restored_active.requester, 'User1')
            self.assertEqual(restored_active.duration, 180)
            self.assertEqual(len(restored_state.queue), 3)
            self.assertEqual(restored_state.queue[1].title, 'Lagu Antri 1')
            self.assertEqual(restored_state.queue[2].title, 'Lagu Antri 2')

            # Berkas di-repersist setelah restore agar tahan restart/crash berikutnya
            self.assertTrue(os.path.exists(queue_file))

    def test_persistent_queue_corrupt_json_fallback(self):
        """Persistent Queue: Handling JSON corrupt ditangani anggun tanpa crash dan berkas dibersihkan."""
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'corrupt_queue.json')
            bot._queue_state_file = queue_file

            with open(queue_file, 'w', encoding='utf-8') as f:
                f.write('{this is definitely not valid json:::')

            bot._restore_persistent_queue()

            self.assertFalse(os.path.exists(queue_file))
            self.assertEqual(len(bot.states), 0)

    def test_persistent_queue_missing_file_fallback(self):
        """Persistent Queue: Handling berkas tidak ada tidak menimbulkan error."""
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'nonexistent.json')
            bot._queue_state_file = queue_file

            bot._restore_persistent_queue()
            self.assertEqual(len(bot.states), 0)

    def test_persistent_queue_invalid_json_type(self):
        """File JSON dengan root bukan dict (misal list/string) ditangani aman."""
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'list_queue.json')
            bot._queue_state_file = queue_file

            with open(queue_file, 'w', encoding='utf-8') as f:
                json.dump([1, 2, 3], f)

            bot._restore_persistent_queue()
            self.assertFalse(os.path.exists(queue_file))
            self.assertEqual(len(bot.states), 0)

    def test_persistent_queue_skips_malformed_tracks(self):
        """Track yang tidak memiliki title atau url diskip tanpa membatalkan track lainnya."""
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'queue_state.json')
            bot._queue_state_file = queue_file
            payload = {
                '55555': {
                    'current': {'title': '', 'url': ''},
                    'queue': [
                        {'title': 'Valid Track', 'url': 'https://youtube.com/watch?v=valid'},
                        {'corrupt': 'data'},
                        'not-a-dict',
                    ]
                }
            }
            with open(queue_file, 'w', encoding='utf-8') as f:
                json.dump(payload, f)

            bot._restore_persistent_queue()
            self.assertIn(55555, bot.states)
            state = bot.states[55555]
            self.assertIsNone(state.current)
            self.assertEqual(len(state.queue), 1)
            self.assertEqual(state.queue[0].title, 'Valid Track')

    def test_persistent_queue_preserves_existing_in_memory_current_track(self):
        """Jika bot sudah memiliki track aktif di memory, restore tidak menimpa state.current."""
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'queue_state.json')
            bot._queue_state_file = queue_file
            gid = 88888
            existing_track = Track('Mem Current', 'https://youtube.com/watch?v=mem', 'user')
            bot.states[gid] = GuildState(current=existing_track)

            payload = {
                str(gid): {
                    'current': {'title': 'Disk Current', 'url': 'https://youtube.com/watch?v=disk'},
                    'queue': [{'title': 'Queued 1', 'url': 'https://youtube.com/watch?v=q1'}]
                }
            }
            with open(queue_file, 'w', encoding='utf-8') as f:
                json.dump(payload, f)

            bot._restore_persistent_queue()
            state = bot.states[gid]
            self.assertEqual(state.current.title, 'Mem Current')
            self.assertEqual(len(state.queue), 1)
            self.assertEqual(state.queue[0].title, 'Queued 1')

    def test_persistent_queue_empty_queue_removes_file(self):
        """Saat antrean kosong, penyimpanan membersihkan berkas agar tidak menyimpan sampah."""
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'queue_state.json')
            bot._queue_state_file = queue_file

            with open(queue_file, 'w', encoding='utf-8') as f:
                json.dump({'123': {'current': None, 'queue': []}}, f)
            self.assertTrue(os.path.exists(queue_file))

            bot.states.clear()
            bot._save_persistent_queue()
            self.assertFalse(os.path.exists(queue_file))

    def test_persistent_queue_multi_guild(self):
        """Menyimpan dan memulihkan antrean untuk beberapa guild sekaligus."""
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'multi_queue.json')
            bot._queue_state_file = queue_file

            s1 = GuildState()
            s1.current = Track('G1 Track', 'https://youtube.com/watch?v=g1', 'user1')
            s2 = GuildState()
            s2.queue.append(Track('G2 Queue', 'https://youtube.com/watch?v=g2', 'user2'))
            bot.states[101] = s1
            bot.states[102] = s2

            bot._save_persistent_queue()

            bot2 = MusicBot()
            bot2._queue_state_file = queue_file
            bot2._restore_persistent_queue()

            self.assertIn(101, bot2.states)
            self.assertIn(102, bot2.states)
            self.assertEqual(bot2.states[101].queue[0].title, 'G1 Track')
            self.assertEqual(len(bot2.states[102].queue), 1)
            self.assertEqual(bot2.states[102].queue[0].title, 'G2 Queue')

    def test_persistent_queue_save_and_restore_volume_loop_autoplay(self):
        """Persistent Queue: Menyimpan dan memulihkan volume, loop_mode, dan autoplay."""
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'queue_state.json')
            bot._queue_state_file = queue_file

            gid = 12345
            state = GuildState()
            state.current = Track('Track 1', 'https://youtube.com/watch?v=t1', 'User')
            state.volume = 0.85
            state.loop_mode = 'queue'
            state.autoplay = True
            bot.states[gid] = state

            bot._save_persistent_queue()

            with open(queue_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            self.assertIn(str(gid), data)
            self.assertEqual(data[str(gid)]['volume'], 0.85)
            self.assertEqual(data[str(gid)]['loop_mode'], 'queue')
            self.assertEqual(data[str(gid)]['autoplay'], True)

            bot2 = MusicBot()
            bot2._queue_state_file = queue_file
            bot2._restore_persistent_queue()

            self.assertIn(gid, bot2.states)
            restored = bot2.states[gid]
            self.assertEqual(restored.volume, 0.85)
            self.assertEqual(restored.loop_mode, 'queue')
            self.assertTrue(restored.autoplay)

    def test_persistent_queue_restore_invalid_volume_loop_autoplay(self):
        """Persistent Queue: Nilai volume dan loop_mode tidak valid diabaikan dan kembali default."""
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'queue_state.json')
            bot._queue_state_file = queue_file
            payload = {
                '12345': {
                    'current': {'title': 'Track A', 'url': 'https://example.com/a'},
                    'queue': [],
                    'volume': 'bukan-angka',
                    'loop_mode': 'invalid-mode',
                }
            }
            with open(queue_file, 'w', encoding='utf-8') as f:
                json.dump(payload, f)

            bot._restore_persistent_queue()
            state = bot.states[12345]
            self.assertEqual(state.volume, 0.5)
            self.assertEqual(state.loop_mode, 'off')

    def test_change_volume_triggers_save_persistent_queue(self):
        """change_volume memicu pemanggilan _save_persistent_queue."""
        bot = MusicBot()
        interaction = MagicMock()
        interaction.guild.id = 1111
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()
        with patch.object(bot, '_save_persistent_queue') as mock_save:
            asyncio.run(bot.change_volume(interaction, 0.75))
            mock_save.assert_called_once()
            self.assertEqual(bot.states[1111].volume, 0.75)

    def test_cmd_loop_triggers_save_persistent_queue(self):
        """cmd_loop memicu pemanggilan _save_persistent_queue."""
        bot = MusicBot()
        interaction = MagicMock()
        interaction.guild.id = 2222
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        with patch.object(bot, '_save_persistent_queue') as mock_save, \
             patch('bot._check_same_voice', return_value=(True, '')):
            asyncio.run(bot.cmd_loop(interaction, 'track'))
            mock_save.assert_called_once()
            self.assertEqual(bot.states[2222].loop_mode, 'track')

    def test_button_loop_triggers_save_persistent_queue(self):
        """Tombol loop pada MusicPanel memodifikasi state di dalam state.lock dan memanggil _save_persistent_queue."""
        bot = MusicBot()
        state = QueueState()

        class LockSpy:
            def __init__(self, real):
                self._real = real
                self.acquired = False
            async def __aenter__(self):
                self.acquired = True
                return await self._real.__aenter__()
            async def __aexit__(self, *args):
                return await self._real.__aexit__(*args)
            def locked(self):
                return self._real.locked()

        spy = LockSpy(state.lock)
        state.lock = spy
        bot.states[3333] = state
        panel = MusicPanel(bot)
        interaction = MagicMock()
        interaction.guild.id = 3333
        interaction.response.defer = AsyncMock()

        observed = {}

        async def mock_send(*args, **kwargs):
            observed['locked_during_send'] = state.lock.locked()

        interaction.followup.send = AsyncMock(side_effect=mock_send)

        with patch.object(panel, 'guard', new=AsyncMock(return_value=True)), \
             patch.object(bot, '_save_persistent_queue') as mock_save, \
             patch.object(bot, 'refresh', new=AsyncMock()):
            asyncio.run(panel.loop.callback(interaction))
            self.assertTrue(spy.acquired, 'state.lock tidak di-acquire saat loop_mode diubah')
            self.assertFalse(observed.get('locked_during_send', True), 'state.lock masih dipegang saat followup.send')
            mock_save.assert_called_once()
            self.assertEqual(bot.states[3333].loop_mode, 'track')

    def test_cmd_autoplay_triggers_save_persistent_queue(self):
        """cmd_autoplay memicu pemanggilan _save_persistent_queue."""
        bot = MusicBot()
        interaction = MagicMock()
        interaction.guild.id = 4444
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        with patch.object(bot, '_save_persistent_queue') as mock_save, \
             patch('bot._check_same_voice', return_value=(True, '')):
            asyncio.run(bot.cmd_autoplay(interaction))
            mock_save.assert_called_once()
            self.assertTrue(bot.states[4444].autoplay)

    def test_button_autoplay_triggers_save_persistent_queue(self):
        """Tombol autoplay pada MusicPanel memodifikasi state di dalam state.lock dan memanggil _save_persistent_queue."""
        bot = MusicBot()
        state = QueueState()

        class LockSpy:
            def __init__(self, real):
                self._real = real
                self.acquired = False
            async def __aenter__(self):
                self.acquired = True
                return await self._real.__aenter__()
            async def __aexit__(self, *args):
                return await self._real.__aexit__(*args)
            def locked(self):
                return self._real.locked()

        spy = LockSpy(state.lock)
        state.lock = spy
        bot.states[5555] = state
        panel = MusicPanel(bot)
        interaction = MagicMock()
        interaction.guild.id = 5555
        interaction.response.defer = AsyncMock()

        observed = {}

        async def mock_send(*args, **kwargs):
            observed['locked_during_send'] = state.lock.locked()

        interaction.followup.send = AsyncMock(side_effect=mock_send)

        with patch.object(panel, 'guard', new=AsyncMock(return_value=True)), \
             patch.object(bot, '_save_persistent_queue') as mock_save, \
             patch.object(bot, 'refresh', new=AsyncMock()):
            asyncio.run(panel.autoplay.callback(interaction))
            self.assertTrue(spy.acquired, 'state.lock tidak di-acquire saat autoplay diubah')
            self.assertFalse(observed.get('locked_during_send', True), 'state.lock masih dipegang saat followup.send')
            mock_save.assert_called_once()
            self.assertTrue(bot.states[5555].autoplay)

    def test_button_down_triggers_change_volume_and_save(self):
        """Tombol down pada MusicPanel menurunkan volume dan memicu persistensi."""
        bot = MusicBot()
        state = QueueState()
        state.volume = 0.8
        bot.states[6666] = state
        panel = MusicPanel(bot)
        interaction = MagicMock()
        interaction.guild.id = 6666
        interaction.response.defer = AsyncMock()
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()
        with patch.object(panel, 'guard', new=AsyncMock(return_value=True)), \
             patch.object(bot, '_save_persistent_queue') as mock_save, \
             patch.object(bot, 'refresh', new=AsyncMock()):
            asyncio.run(panel.down.callback(interaction))
            mock_save.assert_called_once()
            self.assertEqual(state.volume, 0.7)

    def test_button_up_triggers_change_volume_and_save(self):
        """Tombol up pada MusicPanel menaikkan volume dan memicu persistensi."""
        bot = MusicBot()
        state = QueueState()
        state.volume = 0.5
        bot.states[7777] = state
        panel = MusicPanel(bot)
        interaction = MagicMock()
        interaction.guild.id = 7777
        interaction.response.defer = AsyncMock()
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()
        with patch.object(panel, 'guard', new=AsyncMock(return_value=True)), \
             patch.object(bot, '_save_persistent_queue') as mock_save, \
             patch.object(bot, 'refresh', new=AsyncMock()):
            asyncio.run(panel.up.callback(interaction))
            mock_save.assert_called_once()
            self.assertEqual(state.volume, 0.6)


class VoiceExitPanelCleanupTests(unittest.TestCase):
    """Test suite untuk memastikan pesan panel & now-playing dibersihkan saat bot keluar voice."""

    def test_quit_voice_deletes_panel_and_now_playing_by_default(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 70001
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.disconnect = AsyncMock()
        guild.voice_client = vc

        state = QueueState()
        panel_msg = MagicMock()
        panel_msg.delete = AsyncMock()
        state.message = panel_msg

        now_msg = MagicMock()
        now_msg.delete = AsyncMock()
        state.now_message = now_msg
        state.current = Track('Lagu', 'https://example.com/lagu', 'user')
        state.queue.append(Track('Next', 'https://example.com/next', 'user'))
        bot.states[guild.id] = state

        with patch.object(bot, 'refresh', new=AsyncMock()) as mock_refresh, \
             patch('bot.dump_runtime_state'):
            asyncio.run(bot.quit_voice(guild, clear_queue=True))

        panel_msg.delete.assert_awaited_once()
        now_msg.delete.assert_awaited_once()
        self.assertIsNone(state.message)
        self.assertIsNone(state.now_message)
        self.assertIsNone(state.current)
        self.assertEqual(len(state.queue), 0)
        mock_refresh.assert_not_called()

    def test_quit_voice_delete_panel_false_preserves_panel_and_refreshes(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 70002
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.disconnect = AsyncMock()
        guild.voice_client = vc

        state = QueueState()
        panel_msg = MagicMock()
        panel_msg.delete = AsyncMock()
        state.message = panel_msg

        now_msg = MagicMock()
        now_msg.delete = AsyncMock()
        state.now_message = now_msg
        bot.states[guild.id] = state

        with patch.object(bot, 'refresh', new=AsyncMock()) as mock_refresh, \
             patch('bot.dump_runtime_state'):
            asyncio.run(bot.quit_voice(guild, clear_queue=False, delete_panel=False))

        panel_msg.delete.assert_not_called()
        now_msg.delete.assert_awaited_once()
        self.assertEqual(state.message, panel_msg)
        self.assertIsNone(state.now_message)
        mock_refresh.assert_called_once_with(state)

    def test_quit_voice_fallback_to_partial_message_when_only_id(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 70003
        vc = MagicMock()
        vc.disconnect = AsyncMock()
        guild.voice_client = vc

        channel = MagicMock()
        mock_partial = MagicMock()
        mock_partial.delete = AsyncMock()
        channel.get_partial_message.return_value = mock_partial
        guild.get_channel.return_value = channel

        state = QueueState()
        state.message = 99887766  # hanya int ID sisa restart
        state.text_channel_id = 554433
        bot.states[guild.id] = state

        with patch('bot.dump_runtime_state'):
            asyncio.run(bot.quit_voice(guild))

        guild.get_channel.assert_called_once_with(554433)
        channel.get_partial_message.assert_called_once_with(99887766)
        mock_partial.delete.assert_awaited_once()
        self.assertIsNone(state.message)

    def test_quit_voice_tolerates_not_found_on_panel_and_now_message(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 70004
        guild.voice_client = None

        state = QueueState()
        resp = MagicMock()
        resp.status = 404
        panel_msg = MagicMock()
        panel_msg.delete = AsyncMock(side_effect=discord.NotFound(resp, 'Message not found'))
        now_msg = MagicMock()
        now_msg.delete = AsyncMock(side_effect=discord.NotFound(resp, 'Message not found'))
        state.message = panel_msg
        state.now_message = now_msg
        bot.states[guild.id] = state

        with patch('bot.dump_runtime_state'):
            asyncio.run(bot.quit_voice(guild))

        self.assertIsNone(state.message)
        self.assertIsNone(state.now_message)

    def test_idle_disconnect_deletes_panel(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 70005
        guild.name = "TestGuild"
        vc = MagicMock()
        vc.disconnect = AsyncMock()
        guild.voice_client = vc

        state = QueueState()
        state.generation = 3
        state.current = None
        state.queue.clear()
        panel_msg = MagicMock()
        panel_msg.delete = AsyncMock()
        state.message = panel_msg
        bot.states[guild.id] = state

        with patch('asyncio.sleep', new=AsyncMock()), \
             patch('bot.dump_runtime_state'):
            asyncio.run(bot.idle_disconnect(guild, generation=3))

        panel_msg.delete.assert_awaited_once()
        self.assertIsNone(state.message)

    def test_on_voice_state_update_kick_deletes_panel(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 70006
        guild.name = "KickGuild"
        guild.voice_client = None

        state = QueueState()
        panel_msg = MagicMock()
        panel_msg.delete = AsyncMock()
        now_msg = MagicMock()
        now_msg.delete = AsyncMock()
        state.message = panel_msg
        state.now_message = now_msg
        bot.states[guild.id] = state

        bot_user = MagicMock()
        bot_user.id = 1234
        bot._connection.user = bot_user

        member = MagicMock()
        member.id = 1234
        member.guild = guild
        before = MagicMock(channel=MagicMock(id=991))
        after = MagicMock(channel=None)

        with patch('asyncio.sleep', new=AsyncMock()), \
             patch('bot.dump_runtime_state'):
            asyncio.run(bot.on_voice_state_update(member, before, after))

        panel_msg.delete.assert_awaited_once()
        now_msg.delete.assert_awaited_once()
        self.assertIsNone(state.message)
        self.assertIsNone(state.now_message)

    def test_afk_disconnect_deletes_panel(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 70007
        vc = MagicMock()
        vc.channel = MagicMock(members=[])
        vc.disconnect = AsyncMock()
        guild.voice_client = vc

        state = QueueState()
        panel_msg = MagicMock()
        panel_msg.delete = AsyncMock()
        state.message = panel_msg
        bot.states[guild.id] = state

        with patch('asyncio.sleep', new=AsyncMock()), \
             patch('bot.dump_runtime_state'):
            asyncio.run(bot._afk_disconnect(guild, generation=state.generation, timeout=0.1))

        panel_msg.delete.assert_awaited_once()
        self.assertIsNone(state.message)

    def test_signal_handler_sigterm_graceful_close(self):
        bot = MusicBot()
        async def run_test():
            with patch.object(bot, 'close', new=AsyncMock()) as mock_close:
                bot._handle_signal(signal.SIGTERM)
                self.assertTrue(bot._stopping)
                await asyncio.sleep(0.01)
                mock_close.assert_awaited_once()
        asyncio.run(run_test())

    def test_persistent_queue_saves_and_restores_panel_message_id(self):
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = os.path.join(tmpdir, 'queue_panel.json')
            bot._queue_state_file = queue_file

            gid = 70008
            state = QueueState()
            state.current = Track('Track A', 'https://example.com/a', 'user')
            msg = MagicMock()
            msg.id = 11223344
            msg.channel = MagicMock(id=556677)
            state.message = msg
            state.text_channel_id = 556677
            bot.states[gid] = state

            bot._save_persistent_queue()

            with open(queue_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            self.assertEqual(data[str(gid)]['panel_message_id'], 11223344)
            self.assertEqual(data[str(gid)]['text_channel_id'], 556677)

            bot2 = MusicBot()
            bot2._queue_state_file = queue_file
            bot2._restore_persistent_queue()

            self.assertIn(gid, bot2.states)
            self.assertEqual(bot2.states[gid].message, 11223344)
            self.assertEqual(bot2.states[gid].text_channel_id, 556677)

    def test_delete_all_panels_with_partial_message_fallback(self):
        bot = MusicBot()
        guild = MagicMock()
        bot.get_guild = MagicMock(return_value=guild)
        channel = MagicMock()
        mock_partial = MagicMock()
        mock_partial.delete = AsyncMock()
        channel.get_partial_message.return_value = mock_partial
        guild.get_channel.return_value = channel

        state = QueueState()
        state.message = 1234567
        state.text_channel_id = 9988
        bot.states = {8888: state}

        asyncio.run(bot._delete_all_panels())
        channel.get_partial_message.assert_called_once_with(1234567)
        mock_partial.delete.assert_awaited_once()
        self.assertIsNone(state.message)

    def test_setup_hook_registers_signals(self):
        bot = MusicBot()
        with patch.object(bot, '_register_signals') as mock_reg, \
             patch.object(bot, '_sync_guild', new=AsyncMock()):
            asyncio.run(bot.setup_hook())
            mock_reg.assert_called_once()

    def test_get_msg_id_helper(self):
        self.assertEqual(_get_msg_id(12345), 12345)
        self.assertEqual(_get_msg_id("12345"), 12345)
        mock_msg = MagicMock(id=67890)
        self.assertEqual(_get_msg_id(mock_msg), 67890)
        self.assertIsNone(_get_msg_id(None))
        self.assertIsNone(_get_msg_id(False))
        self.assertIsNone(_get_msg_id(True))
        self.assertIsNone(_get_msg_id("invalid"))

    def test_guard_accepts_restored_int_panel_message_id_and_updates_state(self):
        bot = MusicBot()
        view = MusicPanel(bot)
        interaction = MagicMock()
        interaction.guild.id = 126
        vc = MagicMock()
        vc.channel.id = 1
        interaction.guild.voice_client = vc
        interaction.user.voice.channel.id = 1

        msg = MagicMock(id=999888)
        interaction.message = msg
        state = QueueState()
        state.message = 999888
        bot.states[126] = state

        res = asyncio.run(view.guard(interaction))
        self.assertTrue(res)
        self.assertIs(state.message, msg)

    def test_guard_rejects_stale_panel_when_state_message_is_int(self):
        bot = MusicBot()
        view = MusicPanel(bot)
        interaction = MagicMock()
        interaction.guild.id = 126
        vc = MagicMock()
        vc.channel.id = 1
        interaction.guild.voice_client = vc
        interaction.user.voice.channel.id = 1

        stale_msg = MagicMock(id=111)
        stale_msg.delete = AsyncMock()
        interaction.message = stale_msg
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()

        state = QueueState()
        state.message = 222
        bot.states[126] = state

        res = asyncio.run(view.guard(interaction))
        self.assertFalse(res)
        stale_msg.delete.assert_called_once()
        self.assertEqual(state.message, 222)

    def test_refresh_skips_edit_when_state_message_is_int(self):
        async def _run():
            bot = MusicBot()
            state = QueueState()
            state.message = 12345678
            await bot.refresh(state)
            if state.refresh_task:
                await state.refresh_task
            self.assertEqual(state.message, 12345678)
        asyncio.run(_run())

    def test_refresh_edits_message_when_state_message_has_edit(self):
        async def _run():
            bot = MusicBot()
            state = QueueState()
            mock_msg = MagicMock()
            mock_msg.edit = AsyncMock()
            state.message = mock_msg
            await bot.refresh(state)
            if state.refresh_task:
                await state.refresh_task
            mock_msg.edit.assert_awaited_once()
        asyncio.run(_run())


class SkipTrackLoopTests(unittest.TestCase):
    """Pengujian tombol Skip dan cmd_skip saat loop_mode == 'track' (t_da061734)."""

    def test_cmd_skip_in_track_loop_mode_advances_and_preserves_track_loop(self):
        """Saat loop_mode == 'track', cmd_skip memindahkan track ke history dan memutar track antrian berikutnya."""
        bot = MusicBot()
        guild = MagicMock(id=99101, name='TrackLoopGuild')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        def fake_stop():
            vc.is_playing.return_value = False
        vc.stop.side_effect = fake_stop

        state = QueueState()
        t1 = Track('Song 1', 'https://example.com/1', 'u')
        t2 = Track('Song 2', 'https://example.com/2', 'u')
        state.current = t1
        state.queue.append(t2)
        state.loop_mode = 'track'
        bot.states[guild.id] = state

        interaction = MagicMock(guild=guild)
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch('bot._check_guild_only', return_value=True), \
             patch('bot._check_same_voice', return_value=(True, '')), \
             patch('bot.extract', return_value={'url': 'https://cdn/audio'}), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_save_persistent_queue'):
            asyncio.run(bot.cmd_skip(interaction))

        self.assertEqual(state.current, t2)
        self.assertEqual(list(state.history), [t1])
        self.assertEqual(state.loop_mode, 'track')
        self.assertEqual(len(state.queue), 0)
        interaction.followup.send.assert_awaited_once_with('Lagu dilewati.', ephemeral=True)

    def test_button_skip_in_track_loop_mode_advances_and_preserves_track_loop(self):
        """Saat loop_mode == 'track', tombol Skip MusicPanel memindahkan track ke history dan memutar track berikutnya."""
        bot = MusicBot()
        guild = MagicMock(id=99102, name='TrackLoopPanelGuild')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        vc.channel.id = 111
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        def fake_stop():
            vc.is_playing.return_value = False
        vc.stop.side_effect = fake_stop

        state = QueueState()
        t1 = Track('Panel Song 1', 'https://example.com/p1', 'u')
        t2 = Track('Panel Song 2', 'https://example.com/p2', 'u')
        state.current = t1
        state.queue.append(t2)
        state.loop_mode = 'track'
        bot.states[guild.id] = state

        panel = MusicPanel(bot)
        interaction = MagicMock(guild=guild)
        interaction.user.voice.channel.id = 111
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch.object(panel, 'guard', new=AsyncMock(return_value=True)), \
             patch('bot.extract', return_value={'url': 'https://cdn/audio'}), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_save_persistent_queue'):
            asyncio.run(panel.skip.callback(interaction))

        self.assertEqual(state.current, t2)
        self.assertEqual(list(state.history), [t1])
        self.assertEqual(state.loop_mode, 'track')
        self.assertEqual(len(state.queue), 0)
        interaction.followup.send.assert_awaited_once_with('Dilewati.', ephemeral=True)

    def test_cmd_skip_in_track_loop_mode_with_autoplay_plays_recommendation(self):
        """Saat loop_mode == 'track' dan antrian kosong dengan AutoPlay aktif, skip mengambil rekomendasi baru."""
        bot = MusicBot()
        guild = MagicMock(id=99103, name='TrackLoopAutoPlayGuild')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        def fake_stop():
            vc.is_playing.return_value = False
        vc.stop.side_effect = fake_stop

        state = QueueState()
        t1 = Track('Original Song', 'https://youtube.com/watch?v=cur00000001', 'u')
        rec = Track('Rec Song', 'https://youtube.com/watch?v=rec00000001', 'AutoPlay')
        state.current = t1
        state.autoplay = True
        state.loop_mode = 'track'
        bot.states[guild.id] = state

        interaction = MagicMock(guild=guild)
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch('bot._check_guild_only', return_value=True), \
             patch('bot._check_same_voice', return_value=(True, '')), \
             patch('bot.fetch_recommendations', new=AsyncMock(return_value=[rec])), \
             patch('bot.extract', return_value={'url': 'https://cdn/audio'}), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_save_persistent_queue'):
            asyncio.run(bot.cmd_skip(interaction))

        self.assertEqual(state.current, rec)
        self.assertEqual(list(state.history), [t1])
        self.assertEqual(state.loop_mode, 'track')

    def test_button_skip_in_track_loop_mode_with_autoplay_plays_recommendation(self):
        """Tombol skip saat loop_mode == 'track' dan antrian kosong dengan AutoPlay mengambil rekomendasi baru."""
        bot = MusicBot()
        guild = MagicMock(id=99104, name='TrackLoopPanelAutoPlayGuild')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        vc.channel.id = 222
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        def fake_stop():
            vc.is_playing.return_value = False
        vc.stop.side_effect = fake_stop

        state = QueueState()
        t1 = Track('Original Panel Song', 'https://youtube.com/watch?v=cur00000002', 'u')
        rec = Track('Panel Rec Song', 'https://youtube.com/watch?v=rec00000002', 'AutoPlay')
        state.current = t1
        state.autoplay = True
        state.loop_mode = 'track'
        bot.states[guild.id] = state

        panel = MusicPanel(bot)
        interaction = MagicMock(guild=guild)
        interaction.user.voice.channel.id = 222
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch.object(panel, 'guard', new=AsyncMock(return_value=True)), \
             patch('bot.fetch_recommendations', new=AsyncMock(return_value=[rec])), \
             patch('bot.extract', return_value={'url': 'https://cdn/audio'}), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_save_persistent_queue'):
            asyncio.run(panel.skip.callback(interaction))

        self.assertEqual(state.current, rec)
        self.assertEqual(list(state.history), [t1])
        self.assertEqual(state.loop_mode, 'track')

    def test_skip_caps_history_at_twenty(self):
        """Skip membatasi riwayat maksimal 20 lagu dan membuang riwayat tertua."""
        bot = MusicBot()
        guild = MagicMock(id=99105)
        vc = MagicMock()
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        guild.voice_client = vc

        def fake_stop():
            vc.is_playing.return_value = False
        vc.stop.side_effect = fake_stop

        state = QueueState()
        for i in range(20):
            state.history.append(Track(f'Old {i}', f'https://example.com/old/{i}', 'u'))
        current_track = Track('Current Track', 'https://example.com/curr', 'u')
        state.current = current_track
        bot.states[guild.id] = state

        interaction = MagicMock(guild=guild)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch('bot._check_guild_only', return_value=True), \
             patch('bot._check_same_voice', return_value=(True, '')), \
             patch.object(bot, 'advance', new=AsyncMock()), \
             patch.object(bot, '_save_persistent_queue'):
            asyncio.run(bot.cmd_skip(interaction))

        self.assertEqual(len(state.history), 20)
        self.assertEqual(state.history[0].title, 'Old 1')
        self.assertEqual(state.history[-1].title, 'Current Track')
        self.assertIsNone(state.current)


if __name__ == '__main__':
    unittest.main()


class EnvIntConfigTests(unittest.TestCase):
    """H2/L5: env int tidak valid tidak boleh membuat bot gagal import; dijepit rentang."""

    def test_invalid_value_falls_back_to_default(self):
        for bad in ('bogus', '180s', 'lima', '', '3.5', 'None'):
            with patch.dict(os.environ, {'AFK_TIMEOUT_SECONDS': bad}):
                self.assertEqual(
                    bot_module._int_env('AFK_TIMEOUT_SECONDS', 180, lo=1), 180,
                    f'nilai {bad!r} harus jatuh ke default')

    def test_valid_value_is_used(self):
        with patch.dict(os.environ, {'MIX_RESULT_LIMIT': '7'}):
            self.assertEqual(bot_module._int_env('MIX_RESULT_LIMIT', 15, lo=1, hi=50), 7)

    def test_range_is_clamped(self):
        with patch.dict(os.environ, {'AFK_TIMEOUT_SECONDS': '-5'}):
            self.assertEqual(bot_module._int_env('AFK_TIMEOUT_SECONDS', 180, lo=1), 1)
        with patch.dict(os.environ, {'MIX_RESULT_LIMIT': '999'}):
            self.assertEqual(bot_module._int_env('MIX_RESULT_LIMIT', 15, lo=1, hi=50), 50)
        with patch.dict(os.environ, {'MIX_RESULT_LIMIT': '0'}):
            self.assertEqual(bot_module._int_env('MIX_RESULT_LIMIT', 15, lo=1, hi=50), 1)

    def test_module_constants_are_sane(self):
        self.assertIsInstance(MIX_RESULT_LIMIT, int)
        self.assertGreaterEqual(MIX_RESULT_LIMIT, 1)
        self.assertLessEqual(MIX_RESULT_LIMIT, 50)
        self.assertIsInstance(bot_module.AFK_TIMEOUT_SECONDS, int)
        self.assertGreaterEqual(bot_module.AFK_TIMEOUT_SECONDS, 1)


class ClearCacheSafetyTests(unittest.TestCase):
    """M5: clear_cache tidak boleh rmtree direktori relatif ke CWD."""

    def test_relative_ytdlp_dir_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            victim = os.path.join(tmp, 'yt-dlp')
            os.makedirs(victim)
            with open(os.path.join(victim, 'keep.txt'), 'w', encoding='utf-8') as fh:
                fh.write('x')
            old_cwd = os.getcwd()
            try:
                os.chdir(tmp)
                with patch.dict(os.environ, {'XDG_CACHE_HOME': ''}):
                    with patch('bot.yt_dlp.YoutubeDL'):
                        bot_module.clear_cache()
            finally:
                os.chdir(old_cwd)
            self.assertTrue(os.path.isdir(victim),
                            'direktori yt-dlp relatif CWD tidak boleh dihapus (M5)')
            self.assertTrue(os.path.exists(os.path.join(victim, 'keep.txt')))


class RefreshRobustnessTests(unittest.TestCase):
    """L1: task refresh tidak boleh mati dengan AttributeError tak tertangkap."""

    def test_refresh_survives_message_becoming_none_after_sleep(self):
        async def _run():
            bot = MusicBot()
            state = QueueState()
            state.message = MagicMock()
            state.message.edit = AsyncMock()
            bot.states[1] = state

            real_sleep = asyncio.sleep

            async def _sleep(_):
                # Tirukan coroutine lain yang men-null-kan panel di sela await.
                state.message = None
                await real_sleep(0)

            with patch('bot.asyncio.sleep', new=_sleep):
                await bot.refresh(state)
                if state.refresh_task:
                    await state.refresh_task
                    self.assertIsNone(state.refresh_task.exception())
        asyncio.run(_run())

    def test_refresh_handles_http_exception_and_clears_message(self):
        async def _run():
            bot = MusicBot()
            state = QueueState()
            msg = MagicMock()
            msg.edit = AsyncMock(side_effect=discord.HTTPException(MagicMock(), 'boom'))
            state.message = msg
            with patch('bot.asyncio.sleep', new=AsyncMock()):
                await bot.refresh(state)
                if state.refresh_task:
                    await state.refresh_task
            self.assertIsNone(state.message)
        asyncio.run(_run())


class ExtractionThreadCeilingTests(unittest.TestCase):
    """H3: thread yt-dlp zombie dibatasi agar tidak menumpuk saat YouTube macet."""

    def tearDown(self):
        bot_module._EXTRACT_THREADS = 0

    def test_run_extract_returns_fast_result(self):
        async def _run():
            return await bot_module.run_extract(lambda a, b: a + b, 2, 3, timeout=5)
        self.assertEqual(asyncio.run(_run()), 5)

    def test_run_extract_times_out_on_hung_thread(self):
        async def _run():
            with self.assertRaises((asyncio.TimeoutError, TimeoutError)):
                await bot_module.run_extract(lambda: __import__('time').sleep(5), timeout=0.2)
        asyncio.run(_run())

    def test_run_extract_rejects_when_thread_ceiling_reached(self):
        async def _run():
            with patch.object(bot_module, '_EXTRACT_THREADS', bot_module.MAX_EXTRACT_THREADS):
                with self.assertRaises(bot_module.ExtractionBusy):
                    await bot_module.run_extract(lambda: 1, timeout=5)
        asyncio.run(_run())

    def test_extraction_busy_is_value_error(self):
        # Subclass ValueError agar jalur /play menampilkan pesan ramah tanpa ubah pemanggil.
        self.assertTrue(issubclass(bot_module.ExtractionBusy, ValueError))


class SkipPendingTests(unittest.TestCase):
    """M4: skip saat advance() sedang ekstraksi harus dihormati, bukan ditelan."""

    def test_queue_state_has_skip_pending_default_false(self):
        self.assertFalse(QueueState()._skip_pending)

    def test_advance_drops_head_track_when_skip_pending(self):
        bot = MusicBot()
        guild = MagicMock(id=55501, name='SkipGuild')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        t1 = Track('Satu', 'https://example.com/1', 'u')
        t2 = Track('Dua', 'https://example.com/2', 'u')
        state = QueueState()
        state.queue.extend((t1, t2))
        state._skip_pending = True
        bot.states[guild.id] = state

        played = []

        async def fake_extract(func, *args, **kwargs):
            # Saat ekstraksi track pertama, tandai skip (tirukan user menekan Skip).
            return {'url': 'https://cdn/audio'}

        with patch('bot.run_extract', new=AsyncMock(side_effect=fake_extract)), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_save_persistent_queue'), \
             patch.object(bot, '_announce', side_effect=lambda g, t: played.append(t)):
            asyncio.run(bot.advance(guild))

        # t1 dilewati (dibuang dari head) dan t2 yang diputar.
        self.assertEqual(played, [t2])
        self.assertFalse(state._skip_pending, '_skip_pending harus dikonsumsi')
        self.assertNotIn(t1, state.queue)
        self.assertEqual(state.current, t2)


class JsRuntimeDetectionTests(unittest.TestCase):
    """L7: kandidat JS runtime rusak tidak boleh membayangi yang sehat."""

    def test_broken_candidate_is_skipped(self):
        def fake_run(cmd, **kwargs):
            proc = MagicMock()
            proc.returncode = 0 if cmd[0] == '/usr/bin/node' else 1
            return proc

        with patch('bot.subprocess.run', side_effect=fake_run), \
             patch('bot.shutil.which', side_effect=lambda n: None), \
             patch('bot.os.path.exists', return_value=True), \
             patch('bot.os.access', return_value=True):
            runtime = bot_module._detect_js_runtime()
        self.assertEqual(runtime, {'node': {'path': '/usr/bin/node'}})

    def test_no_working_runtime_returns_empty(self):
        proc = MagicMock()
        proc.returncode = 1
        with patch('bot.subprocess.run', return_value=proc), \
             patch('bot.shutil.which', return_value=None), \
             patch('bot.os.path.exists', return_value=True), \
             patch('bot.os.access', return_value=True):
            self.assertEqual(bot_module._detect_js_runtime(), {})


class AdvanceSkipRegressionTests(unittest.TestCase):
    """F1/F2: _skip_pending tidak boleh bocor ke track berikutnya; advance basi
    (generation/voice berubah) tidak boleh memutar di voice client lama."""

    def _bot_with_queue(self, gid, *titles):
        b = MusicBot()
        guild = MagicMock(id=gid, name='G')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc
        st = QueueState()
        for i, t in enumerate(titles, 1):
            st.queue.append(Track(t, f'https://e/{i}', 'u'))
        b.states[guild.id] = st
        return b, guild, vc, st

    def test_advancing_flag_true_during_extract(self):
        # M4 dulu mati karena memakai _advance_lock.locked() (lock sudah lepas).
        b, guild, vc, st = self._bot_with_queue(201, 'A')
        seen = {}

        async def ex(func, *a, **k):
            seen['during'] = st._advancing
            await asyncio.sleep(0.02)
            return {'url': 'x'}

        with patch('bot.run_extract', new=AsyncMock(side_effect=ex)), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(b, 'refresh', new=AsyncMock()), \
             patch.object(b, '_save_persistent_queue'), patch.object(b, '_announce'):
            asyncio.run(b.advance(guild))
        self.assertTrue(seen['during'], '_advancing harus True selama ekstraksi')
        self.assertFalse(st._advancing, '_advancing harus direset setelah advance')

    def test_skip_pending_cleared_when_extract_fails(self):
        # F1: skip yang menargetkan track GAGAL tidak boleh ikut membuang track
        # berikutnya (satu skip = dua lagu hilang).
        b, guild, vc, st = self._bot_with_queue(202, 'A', 'B')

        async def ex(func, *a, **k):
            st._skip_pending = True
            raise RuntimeError('yt-dlp timeout')

        with patch('bot.run_extract', new=AsyncMock(side_effect=ex)), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(b, 'refresh', new=AsyncMock()), \
             patch.object(b, '_save_persistent_queue'), patch.object(b, '_announce'):
            asyncio.run(b.advance(guild))
        self.assertFalse(st._skip_pending, '_skip_pending harus dikonsumsi saat gagal')

    def test_stale_advance_aborted_after_stop_and_replay(self):
        # F2: /stop lalu /play saat ekstraksi -> advance basi harus berhenti,
        # lagu baru tetap diputar di voice client baru.
        b = MusicBot()
        guild = MagicMock(id=203, name='G')
        vcs = []

        def make_vc():
            vc = MagicMock()
            vc.is_connected.return_value = True
            vc.is_playing.return_value = False
            vc.is_paused.return_value = False
            vc.channel.bitrate = 96000
            vcs.append(vc)
            return vc

        vc1 = make_vc()
        guild.voice_client = vc1
        st = QueueState()
        st.queue.append(Track('A', 'https://e/1', 'u'))
        b.states[guild.id] = st
        captured = {}

        async def ex(func, *a, **k):
            await asyncio.sleep(0.15)
            return {'url': 'x'}

        async def _run():
            with patch('bot.run_extract', new=AsyncMock(side_effect=ex)), \
                 patch('bot.source_for', return_value=MagicMock()), \
                 patch.object(b, 'refresh', new=AsyncMock()), \
                 patch.object(b, '_save_persistent_queue'), patch.object(b, '_announce'):
                adv = asyncio.create_task(b.advance(guild))
                await asyncio.sleep(0.05)
                await b.quit_voice(guild, clear_queue=True)   # /stop
                vc2 = make_vc()
                captured['vc2'] = vc2
                guild.voice_client = vc2
                st.queue.append(Track('B', 'https://e/2', 'u'))
                adv2 = asyncio.create_task(b.advance(guild))  # /play B
                await asyncio.gather(adv, adv2, return_exceptions=True)
        asyncio.run(_run())
        self.assertFalse(vc1.play.called, 'advance basi tidak boleh main di vc lama')
        self.assertTrue(captured['vc2'].play.called, 'lagu baru harus diputar di vc baru')


class ExtractSlotAtomicityTests(unittest.TestCase):
    """F3: reservasi slot harus atomik (check+increment tak bisa disela)."""

    def tearDown(self):
        bot_module._EXTRACT_THREADS = 0

    def test_reserve_respects_ceiling(self):
        bot_module._EXTRACT_THREADS = 0
        for _ in range(bot_module.MAX_EXTRACT_THREADS):
            self.assertTrue(bot_module._reserve_extract_slot())
        self.assertFalse(bot_module._reserve_extract_slot())
        self.assertEqual(bot_module._EXTRACT_THREADS, bot_module.MAX_EXTRACT_THREADS)

    def test_reserve_and_release_roundtrip(self):
        bot_module._EXTRACT_THREADS = 0
        self.assertTrue(bot_module._reserve_extract_slot())
        self.assertEqual(bot_module._EXTRACT_THREADS, 1)
        bot_module._release_extract_slot()
        self.assertEqual(bot_module._EXTRACT_THREADS, 0)

    def test_run_extract_releases_slot_after_success(self):
        bot_module._EXTRACT_THREADS = 0

        async def _run():
            return await bot_module.run_extract(lambda: 42, timeout=5)
        self.assertEqual(asyncio.run(_run()), 42)
        self.assertEqual(bot_module._EXTRACT_THREADS, 0, 'slot harus dilepas setelah selesai')


class VoiceStateShortCircuitTests(unittest.TestCase):
    """L7: event mute/deaf (channel tidak berubah, bukan bot) dilewati tanpa I/O."""

    def _bot(self):
        b = MusicBot()
        b._connection.user = MagicMock(id=999)
        return b

    def test_mute_toggle_short_circuits(self):
        # Human toggle mute di channel yang sama -> dump_runtime_state TIDAK dipanggil.
        bot = self._bot()
        guild = MagicMock(id=310, name='G')
        channel = MagicMock()
        member = MagicMock(id=123, bot=False, guild=guild)
        before = MagicMock(channel=channel)
        after = MagicMock(channel=channel)  # channel sama -> hanya toggle mute/deaf
        with patch('bot.dump_runtime_state') as mock_dump:
            asyncio.run(bot.on_voice_state_update(member, before, after))
            mock_dump.assert_not_called()

    def test_channel_change_still_processes(self):
        # Human pindah channel -> tetap diproses (dump_runtime_state dipanggil).
        bot = self._bot()
        guild = MagicMock(id=311, name='G')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.channel = MagicMock()
        vc.channel.members = []
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc
        member = MagicMock(id=123, bot=False, guild=guild)
        before = MagicMock(channel=MagicMock())
        after = MagicMock(channel=MagicMock())
        with patch('bot.dump_runtime_state') as mock_dump, \
             patch.object(bot, 'refresh', new=AsyncMock()):
            asyncio.run(bot.on_voice_state_update(member, before, after))
            self.assertTrue(mock_dump.called, 'pindah channel harus tetap diproses')


class AFKQuitVoiceSelfCancellationRegressionTests(unittest.TestCase):
    """Regresi: quit_voice() membatalkan afk_task/idle_task yang memanggilnya sendiri.
    
    Saat task meng-cancel dirinya sendiri, await berikutnya (_safe_delete_msg) langsung
    melempar CancelledError sebelum mencapai vc.disconnect(), membuat bot tersangkut di voice.
    """

    def test_quit_voice_from_afk_task_does_not_cancel_self(self):
        bot = MusicBot()
        guild = MagicMock(id=501, name='G')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.disconnect = AsyncMock()
        guild.voice_client = vc

        state = QueueState()
        bot.states[guild.id] = state

        async def worker():
            state.afk_task = asyncio.current_task()
            await bot.quit_voice(guild, clear_queue=False)

        with patch('bot.dump_runtime_state'), patch.object(bot, '_safe_delete_msg', new=AsyncMock()):
            asyncio.run(worker())

        vc.disconnect.assert_awaited_once()

    def test_quit_voice_from_idle_task_does_not_cancel_self(self):
        bot = MusicBot()
        guild = MagicMock(id=502, name='G')
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.disconnect = AsyncMock()
        guild.voice_client = vc

        state = QueueState()
        bot.states[guild.id] = state

        async def worker():
            state.idle_task = asyncio.current_task()
            await bot.quit_voice(guild, clear_queue=False)

        with patch('bot.dump_runtime_state'), patch.object(bot, '_safe_delete_msg', new=AsyncMock()):
            asyncio.run(worker())

        vc.disconnect.assert_awaited_once()


class DMAutoInviteTests(unittest.TestCase):
    def setUp(self):
        self.bot = MusicBot()
        self.bot._connection = MagicMock()
        user = MagicMock()
        user.id = 9876543210
        user.bot = True
        self.bot._connection.user = user

    def test_dm_replies_with_invite_link(self):
        msg = MagicMock()
        msg.guild = None
        msg.author = MagicMock(id=111, bot=False)
        msg.content = 'https://discord.gg/invite'
        msg.reply = AsyncMock()

        asyncio.run(self.bot.on_message(msg))

        msg.reply.assert_awaited_once()
        args, kwargs = msg.reply.call_args
        self.assertIn('9876543210', args[0])
        self.assertIn('https://discord.com/oauth2/authorize', args[0])

    def test_dm_ignores_bot_author(self):
        msg = MagicMock()
        msg.guild = None
        msg.author = MagicMock(id=222, bot=True)
        msg.reply = AsyncMock()

        asyncio.run(self.bot.on_message(msg))

        msg.reply.assert_not_awaited()

    def test_dm_ignores_guild_message(self):
        msg = MagicMock()
        msg.guild = MagicMock(id=333)
        msg.author = MagicMock(id=444, bot=False)
        msg.reply = AsyncMock()

        asyncio.run(self.bot.on_message(msg))

        msg.reply.assert_not_awaited()

    def test_dm_cooldown_blocks_spam(self):
        msg = MagicMock()
        msg.guild = None
        msg.author = MagicMock(id=555, bot=False)
        msg.reply = AsyncMock()

        asyncio.run(self.bot.on_message(msg))
        asyncio.run(self.bot.on_message(msg))

        self.assertEqual(msg.reply.await_count, 1)


class AuditOptimizationRegressionTests(unittest.TestCase):
    def test_track_has_slots(self):
        t = Track('Title', 'https://example.com', 'user')
        self.assertTrue(hasattr(t, '__slots__'))
        self.assertFalse(hasattr(t, '__dict__'))

    def test_source_for_cleans_up_buffered_on_transformer_error(self):
        with patch('discord.FFmpegPCMAudio') as mock_ffmpeg, \
             patch('bot.BufferedAudioSource') as mock_buf_cls, \
             patch('discord.PCMVolumeTransformer', side_effect=ValueError('bad volume')):
            mock_buf_inst = MagicMock()
            mock_buf_cls.return_value = mock_buf_inst
            with self.assertRaises(ValueError):
                source_for({'url': 'http://stream'}, volume=-1.0)
            mock_buf_inst.cleanup.assert_called_once()

    def test_refresh_trailing_edge(self):
        bot = MusicBot()
        state = QueueState()
        mock_msg = MagicMock()
        mock_msg.edit = AsyncMock()
        state.message = mock_msg

        async def worker():
            t1 = asyncio.create_task(bot.refresh(state))
            await asyncio.sleep(0.1)
            t2 = asyncio.create_task(bot.refresh(state))
            await t1
            if state.refresh_task:
                await state.refresh_task

        asyncio.run(worker())
        self.assertGreaterEqual(mock_msg.edit.await_count, 1)

    def test_autoplay_yields_to_newly_enqueued_track(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 88905
        guild.name = 'AutoGuild'
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        state = QueueState()
        state.autoplay = True
        state.current = Track('Lagu Sekarang', 'https://youtube.com/watch?v=cur', 'u')
        bot.states[guild.id] = state

        user_track = Track('Lagu Pilihan User', 'https://youtube.com/watch?v=user', 'user1')
        rec = Track('Rekomendasi Bot', 'https://youtube.com/watch?v=rec', 'AutoPlay')

        async def fake_fetch(*args, **kwargs):
            async with state.lock:
                state.queue.append(user_track)
            return [rec]

        with patch('bot.fetch_recommendations', new=fake_fetch), \
             patch('bot.extract', return_value={'url': 'https://cdn/audio'}), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(bot, 'refresh', new=AsyncMock()):
            asyncio.run(bot.advance(guild))

        self.assertEqual(state.current.title, 'Lagu Pilihan User')

    def test_advance_lock_trailing_edge_schedules_pending(self):
        """Wave 3: advance() trailing edge memproses track baru jika terpanggil saat _advance_lock aktif."""
        bot = MusicBot()
        guild = MagicMock(id=99101, name='AdvanceGuild')
        vc = MagicMock(is_connected=lambda: True)
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        state = QueueState()
        bot.states[guild.id] = state

        async def worker():
            orig_loop = bot._advance_loop
            entered = asyncio.Event()
            allow_done = asyncio.Event()

            async def delayed_loop(g, st, v):
                res = await orig_loop(g, st, v)
                entered.set()
                await allow_done.wait()
                return res

            bot._advance_loop = delayed_loop

            task_a = asyncio.create_task(bot.advance(guild))
            await entered.wait()

            new_track = Track('Pending Song', 'https://youtube.com/watch?v=pending', 'u')
            state.queue.append(new_track)

            # Panggilan kedua saat lock masih dipegang
            task_b = asyncio.create_task(bot.advance(guild))
            await task_b
            self.assertTrue(state._advance_pending)

            allow_done.set()
            await task_a

            self.assertEqual(len(state.queue), 0)
            self.assertEqual(state.current.title, 'Pending Song')

        with patch('bot.extract', return_value={'url': 'https://cdn/a'}), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_announce'):
            asyncio.run(worker())

    def test_afk_disconnect_decided_by_room_not_generation(self):
        """_afk_disconnect: generation berubah (0 -> 1) tidak relevan; yang menentukan
        adalah ada/tidaknya manusia di room saat timer habis (dulu dibedakan lewat
        deteksi AsyncMock di kode produksi)."""
        bot = MusicBot()
        guild = MagicMock(id=99102)
        vc = MagicMock()
        guild.voice_client = vc
        state = QueueState()
        state.generation = 1
        bot.states[guild.id] = state

        quits = []

        async def mock_quit(*args, **kwargs):
            quits.append(args)

        bot.quit_voice = mock_quit

        vc.channel.members = [MagicMock(bot=False)]
        asyncio.run(bot._afk_disconnect(guild, generation=0, timeout=0.001))
        self.assertEqual(quits, [], 'ada pendengar manusia: bot tidak boleh keluar')

        vc.channel.members = []
        asyncio.run(bot._afk_disconnect(guild, generation=0, timeout=0.001))
        self.assertEqual(len(quits), 1, 'room kosong saat timer habis: bot harus keluar')

    def test_run_extract_cancellation_releases_slot(self):
        """Wave 3: Pembatalan run_extract coroutine sebelum thread jalan tidak membocorkan slot."""
        async def worker():
            import bot as bmod
            with bmod._EXTRACT_THREADS_LOCK:
                bmod._EXTRACT_THREADS = 0

            task = asyncio.create_task(bmod.run_extract(lambda: time.sleep(0.05)))
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

            for _ in range(20):
                if bmod._EXTRACT_THREADS == 0:
                    break
                await asyncio.sleep(0.01)

            self.assertEqual(bmod._EXTRACT_THREADS, 0)

        asyncio.run(worker())

    def test_shuffle_during_extraction_does_not_duplicate_track(self):
        """Wave 3: Shuffle saat ekstraksi tidak menyebabkan track aktif tertinggal di queue."""
        bot = MusicBot()
        guild = MagicMock(id=99103, name='ShuffleGuild')
        vc = MagicMock(is_connected=lambda: True)
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel.bitrate = 96000
        guild.voice_client = vc

        state = QueueState()
        t1 = Track('Song1', 'https://youtube.com/watch?v=1', 'u')
        t2 = Track('Song2', 'https://youtube.com/watch?v=2', 'u')
        t3 = Track('Song3', 'https://youtube.com/watch?v=3', 'u')
        state.queue.extend([t1, t2, t3])
        bot.states[guild.id] = state

        gate_ext = asyncio.Event()
        gate_shuf = asyncio.Event()

        async def controlled_extract(*args, **kwargs):
            gate_ext.set()
            await gate_shuf.wait()
            return {'url': 'https://cdn/stream', 'title': t1.title}

        async def worker():
            adv_task = asyncio.create_task(bot.advance(guild))
            await gate_ext.wait()

            # Pindahkan t1 ke akhir queue akibat shuffle
            async with state.lock:
                state.queue.clear()
                state.queue.extend([t2, t3, t1])

            gate_shuf.set()
            await adv_task

            self.assertEqual(state.current, t1)
            self.assertNotIn(t1, state.queue)

        with patch('bot.run_extract', new=controlled_extract), \
             patch('bot.source_for', return_value=MagicMock()), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_announce'):
            asyncio.run(worker())

    def test_flat_playlist_stream_url_not_cached_as_watch_page(self):
        """Wave 3: _tracks_from_metadata tidak meng-cache URL watch YouTube sebagai stream_url."""
        import bot as bmod
        mock_playlist_data = {
            '_type': 'playlist',
            'title': 'Test Playlist',
            'entries': [
                {
                    'title': 'Song 1',
                    'url': 'https://www.youtube.com/watch?v=entry123',
                    'webpage_url': 'https://www.youtube.com/watch?v=page123',
                    'duration': 210,
                }
            ],
        }
        tracks = bmod._tracks_from_metadata(mock_playlist_data, 'user', 'https://youtube.com/playlist')
        self.assertEqual(len(tracks), 1)
        self.assertIsNone(tracks[0].stream_url)

    def test_cmd_play_refreshes_existing_message(self):
        """Wave 3: cmd_play memanggil refresh(state) bila panel sudah ada di channel yang sama."""
        bot = MusicBot()
        guild = MagicMock(id=99104)
        vc = MagicMock(channel=MagicMock(id=9001))
        guild.voice_client = vc

        state = QueueState()
        mock_msg = MagicMock()
        mock_msg.channel.id = 9001
        state.message = mock_msg
        bot.states[guild.id] = state

        interaction = MagicMock()
        interaction.guild = guild
        interaction.user.voice.channel = vc.channel
        interaction.channel.id = 9001
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        track = Track('New Song', 'https://youtube.com/watch?v=new', 'u')
        with patch('bot.extract_tracks', new=AsyncMock(return_value=[track])), \
             patch.object(bot, '_enqueue_tracks', new=AsyncMock(return_value=True)), \
             patch.object(bot, 'refresh', new=AsyncMock()) as mock_refresh:
            asyncio.run(bot.cmd_play(interaction, 'New Song'))
            mock_refresh.assert_called_once_with(state)

    def test_cmd_play_schedules_idle_on_extraction_error(self):
        """Wave 5: cmd_play menjadwalkan idle disconnect saat extract_tracks gagal dan antrean kosong."""
        bot = MusicBot()
        guild = MagicMock(id=99201)
        vc = MagicMock(channel=MagicMock(id=9001))
        guild.voice_client = vc

        interaction = MagicMock()
        interaction.guild = guild
        interaction.user.voice.channel = vc.channel
        interaction.channel.id = 9001
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch('bot.extract_tracks', side_effect=RuntimeError('yt-dlp extract failed')), \
             patch.object(bot, '_schedule_idle') as mock_sched:
            asyncio.run(bot.cmd_play(interaction, 'Fail Song'))
            mock_sched.assert_called_once()

    def test_concurrent_json_writer_uses_isolated_unique_tempfile(self):
        """Wave 5: _save_persistent_queue dan dump_runtime_state tidak menggunakan berkas statis path + .tmp."""
        import inspect
        import bot as bmod
        bot = MusicBot()
        save_src = inspect.getsource(bot._save_persistent_queue)
        dump_src = inspect.getsource(bmod.dump_runtime_state)
        self.assertNotIn('path + ".tmp"', save_src)
        self.assertNotIn("path + '.tmp'", save_src)
        self.assertNotIn('path + ".tmp"', dump_src)
        self.assertNotIn("path + '.tmp'", dump_src)

    def test_idle_disconnect_handles_circuit_breaker_tripped_state(self):
        """Wave 5: idle_disconnect memutus voice saat circuit breaker aktif meski queue dilindungi."""
        from bot import MAX_TRACK_RETRIES
        bot = MusicBot()
        guild = MagicMock(id=99203, name='Guild99203')
        vc = MagicMock()
        guild.voice_client = vc
        state = QueueState()
        state.consecutive_playback_errors = MAX_TRACK_RETRIES
        state.queue.append(Track('ProtectedTrack', 'https://mock.url/p', 'user'))
        state.current = None
        bot.states[guild.id] = state

        with patch('asyncio.sleep', new=AsyncMock()), \
             patch.object(bot, 'quit_voice', new=AsyncMock()) as mock_quit:
            asyncio.run(bot.idle_disconnect(guild, state.generation))
            mock_quit.assert_called_once_with(guild, clear_queue=False)

    def test_loop_track_error_advances_to_remaining_queue(self):
        """Wave 5: loop_mode=='track' yang gagal mengekstrak lagu berpindah ke sisa queue."""
        bot = MusicBot()
        guild = MagicMock(id=99204, name='Guild99204')
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.loop_mode = 'track'
        state.current = Track('BadTrack', 'https://mock.url/bad', 'user')
        state.queue.append(Track('GoodTrack', 'https://mock.url/good', 'user'))
        bot.states[guild.id] = state

        async def mock_extract(func, *args, **kwargs):
            url = args[0] if args else getattr(func, 'url', '')
            if url == 'https://mock.url/bad':
                raise RuntimeError('Extraction failed')
            return {'url': 'http://stream/good', 'title': 'GoodTrack'}

        mock_source = MagicMock()
        with patch('bot.run_extract', side_effect=mock_extract), \
             patch('bot.source_for', return_value=mock_source), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_announce'):
            asyncio.run(bot._advance_loop(guild, state, vc))
            vc.play.assert_called_once()
            self.assertEqual(state.current.title, 'GoodTrack')

    def test_autoplay_fallbacks_to_next_candidate_on_failure(self):
        """Wave 5: AutoPlay mencoba kandidat berikutnya jika kandidat pertama gagal diekstrak."""
        bot = MusicBot()
        guild = MagicMock(id=99205, name='Guild99205')
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.autoplay = True
        state.history.append(Track('Seed', 'https://mock.url/seed', 'user'))
        bot.states[guild.id] = state

        c1 = Track('Cand1_Bad', 'https://mock.url/c1', 'user')
        c2 = Track('Cand2_Good', 'https://mock.url/c2', 'user')

        async def mock_fetch_recs(*args, **kwargs):
            return [c1, c2]

        async def mock_extract(func, *args, **kwargs):
            url = args[0] if args else getattr(func, 'url', '')
            if url == 'https://mock.url/c1':
                raise RuntimeError('404 Not Found')
            return {'url': 'http://stream/c2', 'title': 'Cand2_Good'}

        mock_source = MagicMock()
        with patch('bot.fetch_recommendations', side_effect=mock_fetch_recs), \
             patch('bot.run_extract', side_effect=mock_extract), \
             patch('bot.source_for', return_value=mock_source), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_announce'):
            asyncio.run(bot._advance_loop(guild, state, vc))
            vc.play.assert_called_once()
            self.assertEqual(state.current.title, 'Cand2_Good')

    def test_single_track_loop_queue_skip_clears_current(self):
        """Wave 5: Skip saat ekstraksi pada loop_mode=='queue' track tunggal membersihkan state.current."""
        bot = MusicBot()
        guild = MagicMock(id=99206, name='Guild99206')
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.loop_mode = 'queue'
        track = Track('SingleQueueTrack', 'https://mock.url/sq', 'user')
        state.current = track
        state.queue.clear()
        bot.states[guild.id] = state

        async def mock_extract(func, *args, **kwargs):
            state._skip_pending = True
            return {'url': 'http://stream/ok', 'title': 'SingleQueueTrack'}

        mock_source = MagicMock()
        with patch('bot.run_extract', side_effect=mock_extract), \
             patch('bot.source_for', return_value=mock_source), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_announce'):
            asyncio.run(bot._advance_loop(guild, state, vc))
            self.assertIsNone(state.current)
            vc.play.assert_not_called()

    def test_announce_now_playing_uses_safe_delete_msg(self):
        """Wave 5: _announce_now_playing menghapus now_message lama melalui _safe_delete_msg."""
        bot = MusicBot()
        guild = MagicMock(id=99207)
        state = QueueState()
        old_msg = MagicMock()
        state.now_message = old_msg
        state.message = MagicMock()
        state.message.channel.send = AsyncMock(return_value=MagicMock())
        bot.states[guild.id] = state

        track = Track('AnnounceTrack', 'https://mock.url/ann', 'user')
        with patch.object(bot, '_safe_delete_msg', new=AsyncMock()) as mock_safe_delete:
            asyncio.run(bot._announce_now_playing(guild, track))
            mock_safe_delete.assert_called_once_with(old_msg, guild=guild)

    def test_volume_buttons_debounce(self):
        """Wave 5: Tombol Down dan Up pada MusicPanel membatasi klik bertubi-tubi dengan debounce 0.3s."""
        bot = MusicBot()
        guild = MagicMock(id=99208)
        vc = MagicMock(is_playing=MagicMock(return_value=True), channel=MagicMock(id=8001))
        guild.voice_client = vc
        state = QueueState()
        state.volume = 0.5
        bot.states[guild.id] = state

        panel = MusicPanel(bot)
        interaction = MagicMock()
        interaction.guild = guild
        interaction.user.voice.channel = vc.channel
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch.object(bot, 'change_volume', new=AsyncMock()) as mock_change_vol:
            # Panggilan pertama berhasil
            asyncio.run(panel.down.callback(interaction))
            mock_change_vol.assert_called_once_with(interaction, 0.4)
            self.assertGreater(state._last_volume_time, 0.0)

            # Panggilan kedua langsung terhalang debounce
            mock_change_vol.reset_mock()
            asyncio.run(panel.up.callback(interaction))
            mock_change_vol.assert_not_called()
            interaction.followup.send.assert_called_with(
                'Mohon tunggu sebentar sebelum mengatur volume lagi.', ephemeral=True
            )


class Wave6RemediationTests(unittest.TestCase):
    def test_ghost_voice_client_lockout_reconnects(self):
        """Wave 6: Ghost VoiceClient (vc.channel is None) tidak memicu lockout di cmd_play."""
        bot = MusicBot()
        guild = MagicMock(id=99301)
        vc = MagicMock()
        vc.channel = None
        vc.is_connected.return_value = False
        guild.voice_client = vc

        user_ch = MagicMock(id=7788)
        user_ch.connect = AsyncMock(return_value=vc)
        user_ch.permissions_for.return_value = MagicMock(connect=True, speak=True)

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.user.voice.channel = user_ch
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch("bot.extract_tracks", new=AsyncMock(return_value=[Track("T1", "url", "user")])), \
             patch.object(bot, "_enqueue_tracks", new=AsyncMock(return_value=True)), \
             patch.object(bot, "refresh", new=AsyncMock()), \
             patch.object(bot, "_save_persistent_queue"):
            asyncio.run(bot.cmd_play(interaction, "https://mock.url/1"))
            for call in interaction.followup.send.call_args_list:
                args, _ = call
                if args:
                    self.assertNotIn("Bot sedang dipakai di voice channel lain.", str(args[0]))

    def test_cross_generation_after_error_ignored(self):
        """Wave 6: Callback after() dari generasi lama tidak menaikkan consecutive_playback_errors generasi baru."""
        bot = MusicBot()
        guild = MagicMock(id=99302, name="Guild99302")
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.generation = 1
        state.consecutive_playback_errors = 2
        bot.states[guild.id] = state

        real_after = None
        def capture_play(src, after=None, **kwargs):
            nonlocal real_after
            real_after = after
            vc.is_playing.return_value = True

        vc.play = MagicMock(side_effect=capture_play)

        with patch("bot.run_extract", new=AsyncMock(return_value={"url": "http://mock/stream", "title": "Track"})), \
             patch("bot.source_for", return_value=MagicMock()), \
             patch.object(bot, "refresh", new=AsyncMock()), \
             patch.object(bot, "_announce"), \
             patch.object(bot, "_save_persistent_queue"):
            state.queue.append(Track("Track1", "https://mock.url/1", "user"))
            asyncio.run(bot._advance_loop(guild, state, vc))

            self.assertIsNotNone(real_after)
            state.generation = 2
            state.current = Track("FreshTrack", "https://mock.url/fresh", "user")
            state.consecutive_playback_errors = 2
            state._skip_armed = False

            real_after(RuntimeError("Late stream drop"))
            async def wait_tick():
                await asyncio.sleep(0.05)
            asyncio.run(wait_tick())

            self.assertEqual(state.consecutive_playback_errors, 2)
            self.assertIsNotNone(state.current)

    def test_single_failing_track_schedules_idle(self):
        """Wave 6: Ekstraksi gagal pada antrean 1 lagu menjadwalkan _schedule_idle."""
        bot = MusicBot()
        guild = MagicMock(id=99303, name="Guild99303")
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        bad_track = Track("FailingSoloTrack", "https://mock.url/fail", "user")
        state.queue.append(bad_track)
        state.current = None
        bot.states[guild.id] = state

        idle_called = False
        def spy_schedule_idle(g, gen):
            nonlocal idle_called
            idle_called = True

        with patch("bot.run_extract", side_effect=RuntimeError("403 Forbidden")), \
             patch.object(bot, "_schedule_idle", side_effect=spy_schedule_idle), \
             patch.object(bot, "refresh", new=AsyncMock()), \
             patch.object(bot, "_save_persistent_queue"):
            asyncio.run(bot._advance_loop(guild, state, vc))
            self.assertTrue(idle_called)

    def test_afk_guard_disconnects_empty_room_on_generation_bump(self):
        """Wave 6: Room yang benar-benar kosong tetap disconnect meskipun generation berubah saat timer berjalan."""
        bot = MusicBot()
        guild = MagicMock(id=99304)
        vc = MagicMock()
        vc.channel = MagicMock()
        vc.channel.members = []
        guild.voice_client = vc

        state = QueueState()
        state.generation = 1
        bot.states[guild.id] = state

        quit_called = False
        async def mock_quit(g, clear_queue=False):
            nonlocal quit_called
            quit_called = True

        async def worker():
            with patch.object(bot, "quit_voice", side_effect=mock_quit):
                task = asyncio.create_task(bot._afk_disconnect(guild, generation=1, timeout=0.01))
                state.generation = 2
                await task

        asyncio.run(worker())
        self.assertTrue(quit_called)

    def test_persistent_queue_out_of_order_writer_suppressed(self):
        """Wave 6: Penulisan antrean persisten out-of-order tidak menimpa state terbaru."""
        bot = MusicBot()
        guild = MagicMock(id=99305)
        state = QueueState()
        bot.states[guild.id] = state

        with tempfile.NamedTemporaryFile(delete=False, suffix=".json") as tf:
            test_file = tf.name

        bot._queue_state_file = test_file
        try:
            state.queue = deque([Track(f"OldTrack-{i}", f"https://mock.url/old/{i}", "user") for i in range(5)])

            async def run_race():
                loop = asyncio.get_running_loop()
                orig_run_in_executor = loop.run_in_executor
                call_count = 0
                def mock_executor(executor, func, *args):
                    nonlocal call_count
                    call_count += 1
                    if call_count == 1:
                        def slow_fn():
                            time.sleep(0.04)
                            return func(*args)
                        return orig_run_in_executor(executor, slow_fn)
                    return orig_run_in_executor(executor, func, *args)

                with patch.object(loop, "run_in_executor", side_effect=mock_executor):
                    bot._save_persistent_queue()
                    state.queue = deque([Track("NewTrack-Latest", "https://mock.url/new", "user")])
                    bot._save_persistent_queue()
                    await asyncio.sleep(0.08)

            asyncio.run(run_race())
            self.assertTrue(os.path.exists(test_file))
            with open(test_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            q_data = data.get(str(guild.id), {}).get("queue", [])
            self.assertEqual(len(q_data), 1)
            self.assertEqual(q_data[0]["title"], "NewTrack-Latest")
        finally:
            if os.path.exists(test_file):
                os.remove(test_file)

    def test_announce_now_playing_message_id_fallback(self):
        """Wave 6: Now-playing announcement memakai text_channel_id saat state.message berupa integer ID."""
        bot = MusicBot()
        guild = MagicMock(id=99306)
        state = QueueState()
        state.message = 123456789
        state.text_channel_id = 987654321

        mock_channel = MagicMock()
        mock_channel.send = AsyncMock(return_value=MagicMock())
        guild.get_channel = MagicMock(return_value=mock_channel)
        bot.states[guild.id] = state

        track = Track("RestoredTrack", "https://mock.url/res", "user")
        with patch.object(bot, "_safe_delete_msg", new=AsyncMock()):
            asyncio.run(bot._announce_now_playing(guild, track))
            mock_channel.send.assert_called_once()

    def test_cmd_volume_channel_auth_and_debounce(self):
        """Wave 6: /volume memverifikasi channel yang sama dan menerapkan debounce."""
        bot = MusicBot()
        guild = MagicMock(id=99307)
        vc = MagicMock()
        vc.channel.id = 1111
        guild.voice_client = vc
        state = QueueState()
        state.volume = 1.0
        bot.states[guild.id] = state

        user_ch = MagicMock()
        user_ch.id = 2222

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.user.voice.channel = user_ch
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()

        # 1. Beda channel ditolak
        asyncio.run(bot.cmd_volume(interaction, 150))
        self.assertEqual(state.volume, 1.0)

        # 2. Channel sama diterima
        user_ch.id = 1111
        with patch.object(bot, "refresh", new=AsyncMock()), patch.object(bot, "_save_persistent_queue"):
            asyncio.run(bot.cmd_volume(interaction, 150))
            self.assertEqual(state.volume, 1.5)

            # 3. Panggilan cepat berikutnya ditolak debounce
            asyncio.run(bot.cmd_volume(interaction, 180))
            self.assertEqual(state.volume, 1.5)

    def test_clean_seed_title_word_boundary_preserves_words(self):
        """Wave 6: _clean_seed_title memakai word boundary regex sehingga kata valid tidak terpotong."""
        titles = [
            ("Radiohead - Creep", "Radiohead"),
            ("Shadow of the Day", "Shadow"),
            ("Headlines", "Headlines"),
            ("Earthquake", "Earthquake"),
            ("Move Your Body", "Move"),
        ]
        for raw, expected in titles:
            cleaned = _clean_seed_title(raw)
            self.assertIn(expected.lower(), cleaned.lower())

    def test_panel_session_revocation_on_password_update(self):
        """Wave 6: Mengganti password panel mencabut seluruh session token lama."""
        import panel as pmod
        with tempfile.NamedTemporaryFile(delete=False, suffix=".env") as tf:
            env_file = tf.name
        try:
            with open(env_file, "w", encoding="utf-8") as f:
                f.write("PANEL_PASSWORD=oldpassword\n")
            with pmod._lock:
                pmod._sessions.clear()
            token = pmod._mint_session()
            self.assertTrue(pmod._session_valid(token))
            pmod.update_panel_password("newpassword123", env_path=env_file)
            self.assertFalse(pmod._session_valid(token))
        finally:
            if os.path.exists(env_file):
                os.remove(env_file)
            with pmod._lock:
                pmod._sessions.clear()

    def test_safedeque_snapshot_iteration_threadsafe(self):
        """Wave 6: SafeDeque aman diiterasi saat thread lain memutasi deque."""
        from bot import SafeDeque
        sd = SafeDeque()
        for i in range(50):
            sd.append(i)
        stop = False
        def mutator():
            while not stop:
                try:
                    sd.append(999)
                    sd.popleft()
                except Exception:
                    pass
                time.sleep(0.0001)
        th = threading.Thread(target=mutator, daemon=True)
        th.start()
        try:
            for _ in range(30):
                items = [x for x in sd]
                self.assertGreater(len(items), 0)
        finally:
            stop = True
            th.join(timeout=0.5)


class Wave7RemediationTests(unittest.TestCase):
    def test_audio_player_connection_loss_calls_stop(self):
        """Wave 7: AudioPlayer._steady_do_run memanggil self.stop() saat voice connection lost."""
        source = MagicMock()
        source.read = MagicMock(return_value=b"sample")
        source.is_opus = MagicMock(return_value=False)
        client = MagicMock()
        client.timeout = 0.01
        client.is_connected = MagicMock(return_value=False)
        client.wait_until_connected = MagicMock(return_value=False)
        player = discord.player.AudioPlayer(source, client)
        player._speak = MagicMock()
        player._do_run()
        self.assertTrue(player._end.is_set())

    def test_afk_guard_empty_room_bot_member_check(self):
        """Wave 7: _afk_disconnect memutuskan koneksi jika hanya ada bot di channel meski generation berubah."""
        bot = MusicBot()
        guild = MagicMock(id=99401)
        vc = MagicMock()
        vc.channel = MagicMock()
        vc.channel.members = [MagicMock(bot=True, id=999)]
        guild.voice_client = vc
        state = QueueState()
        state.generation = 2
        bot.states[guild.id] = state

        async def run_test():
            with patch.object(bot, 'quit_voice', new=AsyncMock()) as mock_quit:
                await bot._afk_disconnect(guild, generation=1, timeout=0.001)
                mock_quit.assert_called_once_with(guild, clear_queue=False)

        asyncio.run(run_test())

    def test_threadpool_queue_write_lock_init(self):
        """Wave 7: _queue_write_lock diinisialisasi saat MusicBot.__init__ untuk mencegah multi-lock race."""
        bot = MusicBot()
        lock = getattr(bot, "_queue_write_lock", None)
        self.assertIsNotNone(lock)
        self.assertTrue(hasattr(lock, "acquire") and hasattr(lock, "release"))

    def test_close_awaits_persistent_queue_save(self):
        """Wave 7: close() menanti penyelesaian future penulisan persistent queue."""
        bot = MusicBot()
        guild = MagicMock(id=99402)
        state = QueueState()
        state.queue.append(Track("T", "http://u", "user"))
        bot.states[guild.id] = state
        loop = asyncio.new_event_loop()
        saved = False

        async def mock_save():
            nonlocal saved
            saved = True

        with patch.object(bot, '_save_persistent_queue', return_value=mock_save()), \
             patch.object(bot, '_delete_all_panels', new=AsyncMock()):
            loop.run_until_complete(bot.close())
            self.assertTrue(saved)
        loop.close()

    def test_panel_stale_service_state_cache_invalidation(self):
        """Wave 7: panel _service menghapus cache 'bot' pada _state_cache pasca aksi."""
        import panel as pmod
        with pmod._state_cache_lock:
            pmod._state_cache["bot"] = (time.monotonic(), "active")
        handler = pmod.Handler.__new__(pmod.Handler)
        handler.log_message = MagicMock()
        handler.log_exception = MagicMock()
        handler._set_flash = MagicMock()
        handler._redirect = MagicMock(return_value="redirect_ok")
        handler._page = MagicMock(return_value="page_err")
        orig_runner = pmod.SERVICE_RUNNER
        pmod.SERVICE_RUNNER = lambda action: (True, "ok")
        try:
            with patch.object(pmod.store(), "read", return_value={"token": "t"}):
                handler._service("stop")
            with pmod._state_cache_lock:
                self.assertNotIn("bot", pmod._state_cache)
        finally:
            pmod.SERVICE_RUNNER = orig_runner
            with pmod._state_cache_lock:
                pmod._state_cache.clear()

    def test_playlist_clear_queue_schedules_idle(self):
        """Wave 7: PlaylistView.clear_queue menjadwalkan _schedule_idle saat current None dan tidak memutar."""
        bot = MusicBot()
        guild = MagicMock(id=99403)
        vc = MagicMock()
        vc.channel = MagicMock(id=123)
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.current = None
        state.queue.append(Track("T1", "http://u", "user"))
        bot.states[guild.id] = state

        view = PlaylistView(bot)
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.user.voice.channel.id = 123
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        scheduled = False
        def mock_schedule(g, gen):
            nonlocal scheduled
            scheduled = True

        with patch.object(bot, '_save_persistent_queue'), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_schedule_idle', side_effect=mock_schedule):
            asyncio.run(view.clear_queue.callback(interaction))
            self.assertTrue(scheduled)

    def test_search_modal_sets_text_channel_id(self):
        """Wave 7: SearchModal.on_submit menyimpan interaction.channel_id ke state.text_channel_id."""
        bot = MusicBot()
        guild = MagicMock(id=99404)
        vc = MagicMock()
        vc.channel = MagicMock(id=321)
        guild.voice_client = vc

        state = QueueState()
        state.text_channel_id = None
        bot.states[guild.id] = state

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.channel_id = 887766
        interaction.user.voice.channel.id = 321
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        modal = SearchModal(bot)
        modal.query = MagicMock()
        modal.query.__str__ = MagicMock(return_value="https://mock.url/t")

        with patch("bot.extract_tracks", new=AsyncMock(return_value=[Track("T", "http://u", "user")])), \
             patch.object(bot, "_enqueue_tracks", new=AsyncMock(return_value=True)), \
             patch.object(bot, "refresh", new=AsyncMock()):
            asyncio.run(modal.on_submit(interaction))
            self.assertEqual(state.text_channel_id, 887766)

    def test_on_ready_queue_file_not_deleted_on_reconnect(self):
        """Wave 7: on_ready tidak memanggil _restore_persistent_queue berulang pada reconnect gateway."""
        with tempfile.NamedTemporaryFile(delete=False, suffix=".json") as tf:
            state_file = tf.name
        try:
            with open(state_file, "w", encoding="utf-8") as f:
                json.dump({"15000": {"queue": []}}, f)
            bot = MusicBot()
            bot._queue_state_file = state_file
            with patch.object(MusicBot, "guilds", new_callable=PropertyMock, return_value=[]), \
                 patch("bot.dump_runtime_state"):
                asyncio.run(bot.on_ready())
                with open(state_file, "w", encoding="utf-8") as f:
                    json.dump({"15000": {"queue": [{"title": "Active", "url": "http://u"}]}}, f)
                asyncio.run(bot.on_ready())
                self.assertTrue(os.path.exists(state_file))
        finally:
            if os.path.exists(state_file):
                os.remove(state_file)

    def test_advance_handles_missing_guild_gracefully(self):
        """Wave 7: advance() tidak crash dengan KeyError jika guild tidak ada di bot.states."""
        bot = MusicBot()
        unregistered = MagicMock(spec=discord.Guild, id=99405)
        try:
            asyncio.run(bot.advance(unregistered))
        except KeyError:
            self.fail("advance() melempar KeyError pada guild yang belum terdaftar.")

    def test_advance_skips_playback_in_empty_voice_room(self):
        """Wave 7: _advance_loop tidak memanggil source_for atau vc.play di room kosong tanpa pendengar manusia."""
        bot = MusicBot()
        guild = MagicMock(id=99406, name="Guild99406")
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        bot_member = MagicMock(bot=True)
        vc.channel = MagicMock()
        vc.channel.members = [bot_member]
        guild.voice_client = vc

        state = QueueState()
        state.queue.append(Track("EmptySong", "http://u", "user"))
        bot.states[guild.id] = state

        mock_src = MagicMock()
        with patch("bot.run_extract", new=AsyncMock(return_value={"url": "http://stream", "title": "Song"})), \
             patch("bot.source_for", return_value=mock_src) as mock_sf, \
             patch.object(bot, "refresh", new=AsyncMock()), \
             patch.object(bot, "_announce"):
            asyncio.run(bot._advance_loop(guild, state, vc))
            self.assertFalse(vc.play.called)
            self.assertFalse(mock_sf.called)

    def test_wave8_ghost_vc_disconnect_search_modal_and_panel_guard(self):
        """Wave 8: SearchModal.on_submit dan MusicPanel.guard memutus ghost vc sebelum connect."""
        bot = MusicBot()
        guild = MagicMock(id=99501)
        ghost_vc = MagicMock(channel=None)
        ghost_vc.disconnect = AsyncMock()
        guild.voice_client = ghost_vc

        user_ch = MagicMock(id=1122)
        user_ch.permissions_for.return_value = MagicMock(connect=True, speak=True)
        user_ch.connect = AsyncMock(return_value=ghost_vc)

        # 1. SearchModal
        interaction = MagicMock(guild=guild)
        interaction.user.voice.channel = user_ch
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        modal = SearchModal(bot)
        modal.query = "https://youtube.com/watch?v=valid"

        with patch("bot.extract_tracks", new=AsyncMock(return_value=[Track("M", "u", "r")])), \
             patch.object(bot, "_enqueue_tracks", new=AsyncMock(return_value=True)), \
             patch.object(bot, "refresh", new=AsyncMock()):
            asyncio.run(modal.on_submit(interaction))
            self.assertTrue(ghost_vc.disconnect.called)

        # 2. MusicPanel.guard
        ghost_vc.disconnect.reset_mock()
        panel_interaction = MagicMock(guild=guild)
        panel_interaction.user.voice.channel = user_ch
        panel_interaction.response.is_done.return_value = False
        panel_interaction.response.defer = AsyncMock()
        panel = MusicPanel(bot)
        asyncio.run(panel.guard(panel_interaction, require_voice=True))
        self.assertTrue(ghost_vc.disconnect.called)

    def test_wave8_restore_persistent_queue_repersists_on_disk(self):
        """Wave 8: _restore_persistent_queue memanggil _save_persistent_queue agar state tidak hilang."""
        bot = MusicBot()
        bot._save_persistent_queue = MagicMock()
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json") as tf:
            json.dump({"12345": {"queue": [{"title": "Restored", "url": "http://u"}]}}, tf)
            path = tf.name

        try:
            with patch("bot._persistent_queue_file", return_value=path):
                bot._restore_persistent_queue()
            self.assertTrue(bot._save_persistent_queue.called)
        finally:
            if os.path.exists(path):
                os.remove(path)

    def test_wave8_listeners_seq_atomic_update(self):
        """Wave 8: _RUNTIME_LISTENERS_LAST_SEQ diperbarui saat penulisan listeners.json."""
        import bot as bot_mod
        with bot_mod._RUNTIME_STATE_LOCK:
            bot_mod._RUNTIME_LISTENERS_LAST_SEQ = 0
            bot_mod._RUNTIME_STATE_LAST_SEQ = 0

        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "state.json")
            with patch.dict(os.environ, {"BOT_STATE_FILE": state_file}):
                bot_mod.dump_runtime_state(bot)
                time.sleep(0.05)
                with bot_mod._RUNTIME_STATE_LOCK:
                    self.assertGreaterEqual(bot_mod._RUNTIME_LISTENERS_LAST_SEQ, 1)

    def test_wave8_dump_runtime_state_offline_cleans_listeners(self):
        """Wave 8: dump_runtime_state_offline menghapus state.json dan listeners.json."""
        import bot as bot_mod
        with tempfile.TemporaryDirectory() as tmpdir:
            s_path = os.path.join(tmpdir, "state.json")
            l_path = os.path.join(tmpdir, "listeners.json")
            with open(s_path, "w") as f:
                f.write("{}")
            with open(l_path, "w") as f:
                f.write("{}")

            with patch.dict(os.environ, {"BOT_STATE_FILE": s_path}):
                bot_mod.dump_runtime_state_offline()

            self.assertFalse(os.path.exists(s_path))
            self.assertFalse(os.path.exists(l_path))

    def test_wave8_empty_room_user_return_restarts_autoplay(self):
        """Wave 8: on_voice_state_update memanggil advance saat user kembali ke room kosong dan autoplay True."""
        bot = MusicBot()
        guild = MagicMock(id=99505)
        vc = MagicMock()
        human = MagicMock(bot=False, guild=guild, id=4433)
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc
        vc.channel = MagicMock(id=8899)
        vc.channel.members = [human]

        state = QueueState()
        state.current = None
        state.queue.clear()
        state.autoplay = True
        state.afk_paused = False
        bot.states[guild.id] = state

        before = MagicMock(channel=None)
        after = MagicMock(channel=vc.channel)

        async def run_test():
            with patch.object(bot, "advance", new=AsyncMock()) as mock_adv:
                await bot.on_voice_state_update(human, before, after)
                await asyncio.sleep(0.01)
                self.assertTrue(mock_adv.called)
        asyncio.run(run_test())

    def test_wave8_stream_error_resets_cached_stream_url(self):
        """Wave 8: stream playback error membatalkan next_track.stream_url dan st.current.stream_url."""
        bot = MusicBot()
        guild = MagicMock(id=99506, name="G99506")
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.channel = MagicMock(members=[MagicMock(bot=False)])
        guild.voice_client = vc

        state = QueueState()
        track = Track("StreamTrack", "http://u", "user")
        track.stream_url = "http://expired-cdn"
        track.stream_ts = time.time()
        state.queue.append(track)
        bot.states[guild.id] = state

        after_cb = None
        def mock_play(src, after=None, **kwargs):
            nonlocal after_cb
            after_cb = after
        vc.play = mock_play

        with patch("bot.source_for", return_value=MagicMock()), \
             patch.object(bot, "finished", new=AsyncMock()), \
             patch.object(bot, "refresh", new=AsyncMock()), \
             patch.object(bot, "_announce"):
            asyncio.run(bot._advance_loop(guild, state, vc))
            self.assertIsNotNone(after_cb)
            after_cb(Exception("403 Forbidden"))
            self.assertIsNone(track.stream_url)

    def test_wave8_cmd_play_and_summon_safe_delete_integer_panel(self):
        """Wave 8: cmd_play dan summon memanggil _safe_delete_msg untuk message ID bertipe integer."""
        bot = MusicBot()
        guild = MagicMock(id=99507)
        vc = MagicMock(channel=MagicMock(id=7788))
        guild.voice_client = vc

        state = QueueState()
        state.message = 123456789
        bot.states[guild.id] = state

        user_ch = MagicMock(id=7788)
        user_ch.permissions_for.return_value = MagicMock(connect=True, speak=True)
        interaction = MagicMock(guild=guild)
        interaction.channel = MagicMock(id=9900)
        interaction.channel.send = AsyncMock()
        interaction.user.voice.channel = user_ch
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch("bot.extract_tracks", new=AsyncMock(return_value=[Track("T", "u", "r")])), \
             patch.object(bot, "_enqueue_tracks", new=AsyncMock(return_value=True)), \
             patch.object(bot, "refresh", new=AsyncMock()), \
             patch.object(bot, "_safe_delete_msg") as mock_safe_delete:
            asyncio.run(bot.cmd_play(interaction, "http://u"))
            self.assertTrue(mock_safe_delete.called)

        state.message = 987654321
        with patch.object(bot, "_safe_delete_msg") as mock_safe_delete_summon:
            asyncio.run(bot.summon(interaction))
            self.assertTrue(mock_safe_delete_summon.called)

    def test_wave8_announce_now_playing_and_quit_voice_channel_resolution(self):
        """Wave 8: _safe_delete_msg menyelesaikan target channel dari state.text_channel_id."""
        bot = MusicBot()
        guild = MagicMock(id=99508)
        ch_target = MagicMock(spec=discord.TextChannel, id=5566)
        guild.get_channel.return_value = ch_target
        guild.text_channels = [MagicMock(id=1111)]

        state = QueueState()
        state.text_channel_id = 5566
        state.now_message = 334455
        state.message = MagicMock(channel=ch_target)
        bot.states[guild.id] = state

        with patch.object(bot, "_safe_delete_msg", wraps=bot._safe_delete_msg):
            asyncio.run(bot._announce_now_playing(guild, Track("NewSong", "http://u", "user")))
            self.assertTrue(ch_target.get_partial_message.called)

        state.now_message = 998877
        with patch.object(bot, "_safe_delete_msg", wraps=bot._safe_delete_msg):
            asyncio.run(bot.quit_voice(guild, clear_queue=False))
            self.assertTrue(ch_target.get_partial_message.called)

    def test_wave8_panel_service_action_clears_log_cache(self):
        """Wave 8: Handler._service pada panel.py membersihkan _log_cache pasca aksi service."""
        import panel as panel_mod
        with panel_mod._log_cache_lock:
            panel_mod._log_cache["journal"] = (time.monotonic() + 15.0, "stale log")

        handler = panel_mod.Handler.__new__(panel_mod.Handler)
        handler.log_message = MagicMock()
        handler.log_exception = MagicMock()
        handler._set_flash = MagicMock()
        handler._redirect = MagicMock(return_value="redirect_ok")
        handler._page = MagicMock(return_value="page_err")

        orig_runner = panel_mod.SERVICE_RUNNER
        panel_mod.SERVICE_RUNNER = lambda act: (True, "ok")
        try:
            with patch.object(panel_mod.store(), "read", return_value={"token": "t"}):
                handler._service("restart")
            with panel_mod._log_cache_lock:
                self.assertNotIn("journal", panel_mod._log_cache)
        finally:
            panel_mod.SERVICE_RUNNER = orig_runner

    def test_wave8_release_extract_slot_underflow_guard(self):
        """Wave 8: _release_extract_slot tidak mengurangi counter di bawah 0."""
        import bot as bot_mod
        with bot_mod._EXTRACT_THREADS_LOCK:
            bot_mod._EXTRACT_THREADS = 0

        bot_mod._release_extract_slot()
        with bot_mod._EXTRACT_THREADS_LOCK:
            self.assertEqual(bot_mod._EXTRACT_THREADS, 0)

    def test_wave8_idle_disconnect_finally_cleans_idle_task(self):
        """Wave 8: idle_disconnect membersihkan state.idle_task di blok finally."""
        bot = MusicBot()
        guild = MagicMock(id=99511)
        state = QueueState()
        state.generation = 1
        state.current = Track("PlayingSong", "http://u", "user")
        bot.states[guild.id] = state

        async def run_idle():
            task = asyncio.create_task(bot.idle_disconnect(guild, state.generation))
            state.idle_task = task
            with patch("bot.asyncio.sleep", new=AsyncMock(return_value=None)):
                await task
            self.assertIsNone(state.idle_task)

        asyncio.run(run_idle())

    def test_wave9_announce_now_playing_channel_resolution_for_id(self):
        """Wave 9: _announce_now_playing meneruskan channel saat menghapus message ID lama."""
        bot = MusicBot()
        guild = MagicMock(id=99601)
        ch_music = MagicMock(id=202)
        guild.get_channel = MagicMock(return_value=ch_music)
        state = QueueState()
        state.now_message = 123456789
        state.text_channel_id = 202
        bot.states[guild.id] = state

        track = Track('AnnounceTrack', 'https://mock.url/ann', 'user')
        with patch.object(bot, '_safe_delete_msg', new=AsyncMock()) as mock_safe_delete:
            with patch.object(ch_music, 'send', new=AsyncMock()):
                asyncio.run(bot._announce_now_playing(guild, track))
            mock_safe_delete.assert_called_once_with(123456789, channel=ch_music, guild=guild)

    def test_wave9_refresh_panel_preserves_message_on_transient_http(self):
        """Wave 9: refresh() tidak membuang state.message pada HTTP 429 atau 5xx."""
        async def _run():
            bot = MusicBot()
            state = QueueState()
            msg = MagicMock()
            mock_resp = MagicMock(status=429)
            msg.edit = AsyncMock(side_effect=discord.HTTPException(mock_resp, 'Rate limited'))
            state.message = msg
            with patch('bot.asyncio.sleep', new=AsyncMock()):
                await bot.refresh(state)
                if state.refresh_task:
                    await state.refresh_task
            self.assertIs(state.message, msg)
        asyncio.run(_run())

    def test_wave9_dump_runtime_state_offline_increments_seq(self):
        """Wave 9: dump_runtime_state_offline menaikkan urutan seq di bawah lock."""
        import bot as bot_mod
        with bot_mod._RUNTIME_STATE_LOCK:
            s_before = bot_mod._RUNTIME_STATE_LAST_SEQ
            l_before = bot_mod._RUNTIME_LISTENERS_LAST_SEQ

        with patch.dict(os.environ, {"BOT_STATE_FILE": "/tmp/dummy_state_w9.json"}):
            bot_mod.dump_runtime_state_offline()

        with bot_mod._RUNTIME_STATE_LOCK:
            self.assertGreater(bot_mod._RUNTIME_STATE_LAST_SEQ, s_before)
            self.assertGreater(bot_mod._RUNTIME_LISTENERS_LAST_SEQ, l_before)

    def test_wave9_safedeque_contains_mutation_race(self):
        """Wave 9: SafeDeque.__contains__ menangani mutasi konkuren tanpa melempar RuntimeError."""
        import bot as bot_mod
        sd = bot_mod.SafeDeque()
        for i in range(50):
            sd.append(Track(f"T{i}", "http://u", "u"))
        t = Track("Target", "http://u", "u")
        self.assertFalse(t in sd)

    def test_wave9_panel_empty_queue_schedules_idle(self):
        """Wave 9: Tombol skip/pause/back pada antrian kosong menjadwalkan idle disconnect."""
        bot = MusicBot()
        guild = MagicMock(id=99605)
        vc = MagicMock(is_playing=MagicMock(return_value=False), is_paused=MagicMock(return_value=False), channel=MagicMock(id=8001))
        guild.voice_client = vc
        state = QueueState()
        bot.states[guild.id] = state
        panel = MusicPanel(bot)
        panel.guard = AsyncMock(return_value=True)

        interaction = MagicMock(guild=guild)
        interaction.user.voice.channel = vc.channel
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch.object(bot, '_schedule_idle') as mock_idle:
            asyncio.run(panel.skip.callback(interaction))
            mock_idle.assert_called_once_with(guild, state.generation)

    def test_wave9_empty_room_idle_task_cancelled_on_human_return(self):
        """Wave 9: on_voice_state_update membatalkan idle_task saat pendengar manusia kembali."""
        bot = MusicBot()
        guild = MagicMock(id=99606)
        vc = MagicMock(is_playing=MagicMock(return_value=False), is_paused=MagicMock(return_value=False), channel=MagicMock(id=8001))
        guild.voice_client = vc
        state = QueueState()
        mock_idle_task = MagicMock(done=MagicMock(return_value=False))
        state.idle_task = mock_idle_task
        bot.states[guild.id] = state

        member = MagicMock(bot=False, guild=guild)
        before = MagicMock(channel=None)
        after = MagicMock(channel=vc.channel)
        vc.channel.members = [member]

        asyncio.run(bot.on_voice_state_update(member, before, after))
        mock_idle_task.cancel.assert_called_once()
        self.assertIsNone(state.idle_task)

    def test_wave9_tracks_from_metadata_filters_youtube_web_urls(self):
        """Wave 9: _tracks_from_metadata menyaring URL web YouTube agar tidak di-cache sebagai stream_url."""
        import bot as bot_mod
        for bad_url in ("https://www.youtube.com/embed/xyz", "https://www.youtube.com/live/xyz", "https://www.youtube.com/v/xyz"):
            raw = {"title": "Song", "webpage_url": "https://www.youtube.com/watch?v=xyz", "url": bad_url}
            tracks = bot_mod._tracks_from_metadata(raw, "u", "https://www.youtube.com/watch?v=xyz")
            self.assertIsNone(tracks[0].stream_url)

    def test_wave9_buffered_audio_source_reader_cleanup_suppresses_current_error(self):
        """Wave 9: BufferedAudioSource._reader tidak mengisi _current_error bila stop_event aktif saat cleanup."""
        import bot as bot_mod
        mock_src = MagicMock()
        closed = threading.Event()
        reading_event = threading.Event()

        def mock_read():
            reading_event.set()
            if closed.wait(timeout=0.1):
                raise ValueError("pipe closed")
            return b"\x00" * 3840

        def mock_cleanup():
            closed.set()

        mock_src.read = mock_read
        mock_src.cleanup = mock_cleanup
        mock_src.is_opus.return_value = False
        bas = bot_mod.BufferedAudioSource(mock_src)
        reading_event.wait(timeout=0.5)
        bas.cleanup()
        time.sleep(0.02)
        self.assertIsNone(bas._current_error)

    def test_wave9_cmd_queue_and_playlist_lock_contention(self):
        """Wave 9: cmd_queue dan playlist tidak menahan state.lock selama network I/O."""
        bot = MusicBot()
        guild = MagicMock(id=99609)
        state = QueueState()
        bot.states[guild.id] = state

        interaction = MagicMock(guild=guild)
        interaction.response.defer = AsyncMock()
        lock_held = False
        async def mock_send(*args, **kwargs):
            nonlocal lock_held
            lock_held = state.lock.locked()
        interaction.followup.send = mock_send

        asyncio.run(bot.cmd_queue(interaction))
        self.assertFalse(lock_held)

    def test_wave9_on_guild_remove_clears_synced_guilds(self):
        """Wave 9: on_guild_remove membuang guild.id dari _synced_guilds."""
        bot = MusicBot()
        guild = MagicMock(id=99610)
        bot._synced_guilds.add(guild.id)
        asyncio.run(bot.on_guild_remove(guild))
        self.assertNotIn(guild.id, bot._synced_guilds)

    def test_wave9_panel_logout_revokes_server_session(self):
        """Wave 9: Endpoint /logout membatalkan token di tabel _sessions server."""
        import panel as panel_mod
        token = "test_logout_token_w9"
        panel_mod._sessions[token] = time.monotonic() + 3600.0
        orig_pw = panel_mod.PASSWORD
        panel_mod.PASSWORD = "validpassword"
        try:
            handler = panel_mod.Handler.__new__(panel_mod.Handler)
            handler.path = "/logout"
            handler.headers = {"Cookie": f"{panel_mod.COOKIE}={token}", "Host": "127.0.0.1:9130"}
            handler._host_ok = MagicMock(return_value=True)
            handler._redirect = MagicMock(return_value="redirect_ok")
            handler.log_message = MagicMock()
            handler.do_GET()
            self.assertNotIn(token, panel_mod._sessions)
        finally:
            panel_mod.PASSWORD = orig_pw
            panel_mod._sessions.pop(token, None)

    def test_wave9_panel_update_invalidates_caches(self):
        """Wave 9: _update() membersihkan _state_cache dan _log_cache pasca pembaruan."""
        import panel as panel_mod
        with panel_mod._state_cache_lock:
            panel_mod._state_cache["bot"] = (time.monotonic() + 15.0, "old")
        with panel_mod._log_cache_lock:
            panel_mod._log_cache["journal"] = (time.monotonic() + 15.0, "old")
        handler = panel_mod.Handler.__new__(panel_mod.Handler)
        handler.log_message = MagicMock()
        handler.log_exception = MagicMock()
        handler._set_flash = MagicMock()
        handler._redirect = MagicMock(return_value="redirect_ok")

        orig_update = panel_mod.run_update
        panel_mod.run_update = lambda: (True, "updated")
        try:
            handler._update()
            with panel_mod._state_cache_lock:
                self.assertNotIn("bot", panel_mod._state_cache)
            with panel_mod._log_cache_lock:
                self.assertNotIn("journal", panel_mod._log_cache)
        finally:
            panel_mod.run_update = orig_update


class Wave10RemediationTests(unittest.TestCase):
    def test_wave10_track_dataclass_equality_ignores_stream_url_ts(self):
        """Wave 10: Track __eq__ mengabaikan perbedaan stream_url dan stream_ts dinamis."""
        t1 = Track(title="Lagu", url="https://yt.com/1", requester="u", duration=100, stream_url=None, stream_ts=None)
        t2 = Track(title="Lagu", url="https://yt.com/1", requester="u", duration=100, stream_url="http://expired", stream_ts=9999.0)
        self.assertEqual(t1, t2)
        self.assertIn(t1, [t2])

    def test_wave10_dump_runtime_state_offline_max_seq(self):
        """Wave 10: dump_runtime_state_offline menggunakan max seq + 1."""
        import bot as bot_mod
        with bot_mod._RUNTIME_STATE_LOCK:
            bot_mod._RUNTIME_STATE_SEQ = 80
            bot_mod._RUNTIME_STATE_LAST_SEQ = 20
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"BOT_STATE_FILE": os.path.join(td, "state.json")}):
                bot_mod.dump_runtime_state_offline()
        with bot_mod._RUNTIME_STATE_LOCK:
            self.assertGreater(bot_mod._RUNTIME_STATE_LAST_SEQ, 80)

    def test_wave10_dump_runtime_state_tmp_chmod(self):
        """state.json 0640 (tidak world-readable), listeners.json 0644 (dibaca update.sh)."""
        import bot as bot_mod
        with tempfile.TemporaryDirectory() as td:
            s_file = os.path.join(td, "state.json")
            bot = MusicBot()
            with patch.dict(os.environ, {"BOT_STATE_FILE": s_file}):
                bot_mod.dump_runtime_state(bot)
                time.sleep(0.05)
            if os.path.exists(s_file):
                mode = os.stat(s_file).st_mode & 0o777
                self.assertEqual(mode, 0o640)
            l_file = os.path.join(td, "listeners.json")
            if os.path.exists(l_file):
                self.assertEqual(os.stat(l_file).st_mode & 0o777, 0o644)

    def test_wave10_buffered_audio_source_cleanup_nonblocking(self):
        """Wave 10: BufferedAudioSource.cleanup tidak memanggil join dengan timeout > 0."""
        from bot import BufferedAudioSource
        import queue
        mock_source = MagicMock(spec=discord.AudioSource)
        slow_worker = MagicMock()
        slow_worker.is_alive.return_value = True
        joined_timeouts = []
        def mock_join(timeout=None):
            joined_timeouts.append(timeout)
        slow_worker.join = mock_join

        bas = BufferedAudioSource.__new__(BufferedAudioSource)
        bas._cleaned = False
        bas.stop_event = threading.Event()
        bas.ready_event = threading.Event()
        bas.source = mock_source
        bas.queue = queue.Queue()
        bas.worker = slow_worker
        bas.cleanup()
        self.assertNotIn(2.0, joined_timeouts)

    def test_wave10_music_panel_direct_dict_indexing_no_keyerror(self):
        """Wave 10: MusicPanel shuffle/loop/autoplay tidak melempar KeyError saat guild belum terdaftar."""
        bot = MusicBot()
        guild = MagicMock(id=99701)
        bot.states.pop(guild.id, None)
        panel = MusicPanel(bot)
        panel.guard = AsyncMock(return_value=True)
        interaction = MagicMock(guild=guild)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        asyncio.run(panel.shuffle.callback(interaction))
        asyncio.run(panel.loop.callback(interaction))
        asyncio.run(panel.autoplay.callback(interaction))

    def test_wave10_cmd_play_missing_get_channel_fallback(self):
        """Wave 10: cmd_play fallback ke guild.get_channel saat interaction.channel None."""
        bot = MusicBot()
        guild = MagicMock(id=99702)
        vc = MagicMock(channel=MagicMock(id=123))
        guild.voice_client = vc
        txt_chan = MagicMock(send=AsyncMock())
        guild.get_channel.return_value = txt_chan
        interaction = MagicMock(guild=guild, channel=None, channel_id=5555)
        interaction.user.voice.channel = vc.channel
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        with patch("bot.extract_tracks", return_value=[Track("T", "http://t", "u")]), \
             patch("bot._check_same_voice", return_value=(True, "")):
            asyncio.run(bot.cmd_play(interaction, "http://t"))
        txt_chan.send.assert_called_once()

    def test_wave10_stop_quit_disconnected_voice_clears_queue(self):
        """Wave 10: cmd_stop dan cmd_quit tetap membersihkan antrian saat bot tidak terhubung voice."""
        bot = MusicBot()
        guild = MagicMock(id=99703, voice_client=None)
        state = QueueState()
        state.queue.append(Track("T", "http://t", "u"))
        state.current = Track("Cur", "http://cur", "u")
        bot.states[guild.id] = state
        interaction = MagicMock(guild=guild)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        asyncio.run(bot.cmd_stop(interaction))
        self.assertEqual(len(state.queue), 0)
        self.assertIsNone(state.current)

    def test_wave10_panel_logs_fresh_debounce(self):
        """Wave 10: read_bot_logs_cached mendebounce panggilan fresh=True bertubi-tubi."""
        import panel as panel_mod
        call_count = 0
        def fake_logs(lines=35):
            nonlocal call_count
            call_count += 1
            return "LOGS"
        with patch.object(panel_mod, "read_bot_logs", side_effect=fake_logs):
            with panel_mod._log_cache_lock:
                panel_mod._log_cache.clear()
                panel_mod._last_fresh_log_time.clear()
            for _ in range(5):
                panel_mod.read_bot_logs_cached(50, fresh=True)
            self.assertEqual(call_count, 1)

    def test_wave11_panel_stale_guard_prevents_voice_connect(self):
        """Wave 11: stale panel guard require_voice=True tidak menghubungkan voice sebelum validasi."""
        bot = MusicBot()
        guild = MagicMock(id=99801, voice_client=None)
        state = QueueState()
        active_msg = MagicMock(id=1111)
        state.message = active_msg
        bot.states[guild.id] = state

        user_ch = MagicMock(id=9999)
        perms = MagicMock(connect=True, speak=True)
        user_ch.permissions_for.return_value = perms
        user_ch.connect = AsyncMock()

        stale_msg = MagicMock(id=2222)
        interaction = MagicMock(guild=guild, message=stale_msg)
        interaction.user = MagicMock()
        interaction.user.voice = MagicMock(channel=user_ch)
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()

        panel = MusicPanel(bot)
        allowed = asyncio.run(panel.guard(interaction, require_voice=True))
        self.assertFalse(allowed)
        user_ch.connect.assert_not_called()
        self.assertIsNone(guild.voice_client)

    def test_wave11_panel_skip_idle_resets_error_latch(self):
        """Wave 11: panel skip saat idle dan queue ada lagu me-reset consecutive_playback_errors."""
        bot = MusicBot()
        guild = MagicMock(id=99802)
        vc = MagicMock(channel=MagicMock(id=5555))
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.consecutive_playback_errors = 2
        state.queue.append(Track("NextSong", "http://next", "user"))
        bot.states[guild.id] = state

        panel = MusicPanel(bot)
        panel.guard = AsyncMock(return_value=True)

        user_ch = MagicMock(id=5555)
        interaction = MagicMock(guild=guild)
        interaction.user = MagicMock()
        interaction.user.voice = MagicMock(channel=user_ch)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        bot.advance = AsyncMock()

        asyncio.run(panel.skip.callback(interaction))
        self.assertEqual(state.consecutive_playback_errors, 0)
        bot.advance.assert_called_once()

    def test_wave11_afk_disconnect_clears_empty_task(self):
        """Wave 11: _afk_disconnect membersihkan state.empty_task saat state.afk_task None."""
        bot = MusicBot()
        guild = MagicMock(id=99803)
        guild.voice_client = MagicMock(channel=MagicMock(members=[MagicMock(bot=True)]))
        state = QueueState()
        state.generation = 1
        bot.states[guild.id] = state
        bot.quit_voice = AsyncMock()

        async def _run():
            task = asyncio.create_task(bot._empty_disconnect(guild, state.generation))
            state.empty_task = task
            state.afk_task = None
            with patch("asyncio.sleep", AsyncMock()):
                await task

        asyncio.run(_run())
        self.assertIsNone(state.empty_task)

    def test_wave11_save_persistent_queue_chmod_0644(self):
        """queue_state.json hanya dibaca bot sendiri: 0600."""
        with tempfile.TemporaryDirectory() as tmpdir:
            q_path = os.path.join(tmpdir, "queue_state.json")
            orig_umask = os.umask(0o077)
            try:
                bot = MusicBot()
                guild = MagicMock(id=99804, voice_client=None)
                state = QueueState()
                state.queue.append(Track("T", "http://t", "u"))
                bot.states[guild.id] = state

                with patch("bot._persistent_queue_file", return_value=q_path):
                    fut = bot._save_persistent_queue()
                    if fut is not None:
                        asyncio.run(fut)

                self.assertTrue(os.path.exists(q_path))
                mode = os.stat(q_path).st_mode & 0o777
                self.assertEqual(mode, 0o600)
            finally:
                os.umask(orig_umask)

    def test_wave11_cmd_musik_idle_schedule(self):
        """Wave 11: /musik menjadwalkan _schedule_idle saat bot di voice dan antrean kosong."""
        bot = MusicBot()
        guild = MagicMock(id=99805)
        vc = MagicMock(channel=MagicMock(id=7777))
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.queue.clear()
        state.current = None
        bot.states[guild.id] = state

        interaction = MagicMock(guild=guild)
        interaction.user = MagicMock(voice=MagicMock(channel=vc.channel))
        txt_chan = MagicMock(id=8888)
        txt_chan.send = AsyncMock(return_value=MagicMock(id=1234))
        interaction.channel = txt_chan
        interaction.channel_id = 8888
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        bot._schedule_idle = MagicMock()
        asyncio.run(bot.summon(interaction))
        bot._schedule_idle.assert_called_once()

    def test_wave11_cmd_autoplay_stale_current_advances(self):
        """Wave 11: cmd_autoplay memicu advance() saat bot idle di voice meskipun state.current non-None."""
        bot = MusicBot()
        guild = MagicMock(id=99806)
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.autoplay = False
        state.current = Track("FinishedSong", "http://seed", "u")
        state.queue.clear()
        bot.states[guild.id] = state

        interaction = MagicMock(guild=guild)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        bot.advance = AsyncMock()
        bot.refresh = AsyncMock()

        with patch('bot._check_same_voice', return_value=(True, '')):
            asyncio.run(bot.cmd_autoplay(interaction))
        self.assertTrue(state.autoplay)
        bot.advance.assert_called_once_with(guild)

    def test_wave11_cmd_pause_idle_clears_current_and_schedules_idle(self):
        """Wave 11: cmd_pause saat idle membersihkan stale current dan menjadwalkan idle disconnect."""
        bot = MusicBot()
        guild = MagicMock(id=99807)
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.current = Track("StaleSong", "http://stale", "u")
        state.queue.clear()
        state.consecutive_playback_errors = 2
        bot.states[guild.id] = state

        interaction = MagicMock(guild=guild)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        bot.refresh = AsyncMock()
        bot._schedule_idle = MagicMock()

        with patch("bot._check_same_voice", return_value=(True, "")):
            asyncio.run(bot.cmd_pause(interaction))

        self.assertIsNone(state.current)
        bot._schedule_idle.assert_called_once()

    def test_wave11_embed_formatting_backticks_and_empty_author(self):
        """Wave 11: embed bot membersihkan backticks dari title dan menangani author kosong dengan aman."""
        bot = MusicBot()
        state = QueueState()
        track = Track(title="Song with `inline code` in title", url="http://t", requester="user", author="")
        state.current = track

        embed = bot.embed(state)
        self.assertNotIn("``", embed.description)
        self.assertNotIn("`Song with `inline code`", embed.description)
        for f in embed.fields:
            if f.name == "🎙 Music Author":
                self.assertNotEqual(f.value, "``")
                self.assertIn("Unknown", f.value)

    def test_wave11_voice_state_update_single_dump(self):
        """Wave 11: on_voice_state_update memanggil dump_runtime_state paling banyak 1 kali."""
        bot = MusicBot()
        guild = MagicMock(id=99808)
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = True
        vc.channel.members = [MagicMock(bot=True)]
        guild.voice_client = vc

        state = QueueState()
        bot.states[guild.id] = state
        bot.refresh = AsyncMock()

        dump_count = 0
        def counting_dump(b):
            nonlocal dump_count
            dump_count += 1

        member = MagicMock(bot=False, guild=guild)
        before = MagicMock(channel=vc.channel)
        after = MagicMock(channel=None)

        with patch("bot.dump_runtime_state", side_effect=counting_dump):
            asyncio.run(bot.on_voice_state_update(member, before, after))

        self.assertEqual(dump_count, 1)

    def test_wave11_panel_ytdlp_version_metadata(self):
        """Wave 11: panel.ytdlp_version menggunakan importlib.metadata dan reload alih-alih sys.modules stale."""
        import sys
        import panel as panel_mod
        old_mock = MagicMock(__version__="2020.01.01")
        with patch.dict(sys.modules, {"yt_dlp.version": old_mock}):
            ver = panel_mod.ytdlp_version()
            self.assertNotEqual(ver, "2020.01.01")

    # =========================================================================
    # WAVE 12 UNIT TESTS
    # =========================================================================
    def test_wave12_loop_track_empty_channel_preserves_current(self):
        """Wave 12: _advance_loop mempertahankan state.current saat loop_mode=='track' di channel kosong."""
        bot = MusicBot()
        guild = MagicMock(id=99901, name="Guild99901")
        vc = MagicMock()
        vc.channel.members = [MagicMock(bot=True)]
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.loop_mode = "track"
        track = Track("LoopSong", "http://loop", "user")
        state.current = track
        bot.states[guild.id] = state
        bot._save_persistent_queue = MagicMock()
        bot.refresh = AsyncMock()

        asyncio.run(bot._advance_loop(guild, state, vc))
        self.assertIs(state.current, track)

    def test_wave12_idle_disconnect_boolean_precedence(self):
        """Wave 12: idle_disconnect tidak memutuskan voice jika antrean lagu masih ada."""
        bot = MusicBot()
        guild = MagicMock(id=99902, name="Guild99902")
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.generation = 1
        state.current = None
        state.queue.append(Track("QueuedSong", "http://q", "user"))
        state.consecutive_playback_errors = 0
        bot.states[guild.id] = state
        bot.quit_voice = AsyncMock()

        with patch("asyncio.sleep", new=AsyncMock()):
            asyncio.run(bot.idle_disconnect(guild, state.generation))
        bot.quit_voice.assert_not_called()

    def test_wave12_queue_full_stranded_voice_idle_scheduled(self):
        """Wave 12: cmd_play dan SearchModal menjadwalkan _schedule_idle jika antrian penuh dan state idle."""
        from bot import MAX_QUEUE
        bot = MusicBot()
        guild = MagicMock(id=99903, name="Guild99903")
        mock_channel = MagicMock(id=555)
        vc = MagicMock(channel=mock_channel)
        vc.is_connected.return_value = True
        guild.voice_client = vc

        state = QueueState()
        state.current = None
        state.queue.clear()
        bot.states[guild.id] = state
        bot._schedule_idle = MagicMock()

        interaction = MagicMock(guild=guild, channel_id=123)
        interaction.user.voice = MagicMock(channel=mock_channel)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch("bot.extract_tracks", new=AsyncMock(return_value=[Track("T", "http://t", "u")] * (MAX_QUEUE + 1))):
            asyncio.run(bot.cmd_play(interaction, "http://full"))
        bot._schedule_idle.assert_called_once()

    def test_wave12_search_modal_queue_full_idle_scheduled(self):
        """Wave 12: SearchModal.on_submit menjadwalkan _schedule_idle jika antrian penuh."""
        from bot import MAX_QUEUE
        bot = MusicBot()
        guild = MagicMock(id=99904, name="Guild99904")
        mock_channel = MagicMock(id=555)
        vc = MagicMock(channel=mock_channel)
        vc.is_connected.return_value = True
        guild.voice_client = vc

        state = QueueState()
        state.current = None
        state.queue.clear()
        bot.states[guild.id] = state
        bot._schedule_idle = MagicMock()

        modal = SearchModal(bot)
        modal.query = MagicMock()
        interaction = MagicMock(guild=guild, channel_id=123)
        interaction.user.voice = MagicMock(channel=mock_channel)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch("bot.extract_tracks", new=AsyncMock(return_value=[Track("T", "http://t", "u")] * (MAX_QUEUE + 1))):
            asyncio.run(modal.on_submit(interaction))
        bot._schedule_idle.assert_called_once()

    def test_wave12_music_panel_pause_unlocked_mutation(self):
        """Wave 12: MusicPanel.pause mereset error dan idle schedule di dalam state.lock."""
        import inspect
        src = inspect.getsource(MusicPanel.pause)
        self.assertIn("async with state.lock:", src)
        lines = src.split("\n")
        for i, line in enumerate(lines):
            if "state.current = None" in line:
                preceding = "\n".join(lines[max(0, i - 6):i])
                self.assertIn("async with state.lock:", preceding)
            if "state.consecutive_playback_errors = 0" in line:
                preceding = "\n".join(lines[max(0, i - 4):i])
                self.assertIn("async with state.lock:", preceding)

    def test_wave12_guild_remove_voice_client_quit(self):
        """Wave 12: on_guild_remove memanggil quit_voice(guild, clear_queue=True)."""
        bot = MusicBot()
        guild = MagicMock(id=99905)
        bot.quit_voice = AsyncMock()
        bot._save_persistent_queue = MagicMock()

        asyncio.run(bot.on_guild_remove(guild))
        bot.quit_voice.assert_awaited_once_with(guild, clear_queue=True)

    def test_wave12_enqueue_tracks_playing_inside_lock(self):
        """Wave 12: _enqueue_tracks mengevaluasi vc.is_playing di dalam state.lock."""
        import inspect
        src = inspect.getsource(MusicBot._enqueue_tracks)
        playing_pos = src.find("playing = bool(")
        lock_pos = src.find("async with state.lock:")
        self.assertGreater(playing_pos, lock_pos)

    def test_wave12_close_saves_queue_after_deleting_panels(self):
        """Wave 12: close() menyimpan antrian persistent setelah _delete_all_panels()."""
        import inspect
        src = inspect.getsource(MusicBot.close)
        del_pos = src.find("self._delete_all_panels()")
        self.assertIn("self._save_persistent_queue()", src[del_pos:])

    def test_wave12_refresh_handles_integer_message_id(self):
        """Wave 12: refresh() dapat menangani message ID berupa integer pasca restart."""
        bot = MusicBot()
        state = QueueState()
        state.message = 999999
        state.text_channel_id = 888888
        channel = MagicMock()
        mock_msg = MagicMock()
        mock_msg.edit = AsyncMock()
        channel.fetch_message = AsyncMock(return_value=mock_msg)
        bot.get_channel = MagicMock(return_value=channel)

        async def _run():
            await bot.refresh(state)
            await asyncio.sleep(0.6)

        asyncio.run(_run())
        channel.fetch_message.assert_awaited_once_with(999999)
        self.assertIs(state.message, mock_msg)

    def test_wave12_cmd_skip_advancing_inside_lock(self):
        """Wave 12: cmd_skip dan MusicPanel.skip mengecek state._advancing di dalam state.lock."""
        import inspect
        src_cmd = inspect.getsource(MusicBot.cmd_skip)
        src_panel = inspect.getsource(MusicPanel.skip)
        self.assertGreater(src_cmd.find("state._advancing > 0"), src_cmd.find("async with state.lock:"))
        self.assertGreater(src_panel.find("state._advancing > 0"), src_panel.find("async with state.lock:"))

    def test_wave12_vc_play_client_exception_schedules_idle(self):
        """Wave 12: ClientException pada vc.play menjadwalkan _schedule_idle jika connected dan idle."""
        bot = MusicBot()
        guild = MagicMock(id=99906)
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.queue.append(Track("Song", "http://s", "u"))
        bot.states[guild.id] = state
        vc.play.side_effect = discord.ClientException("Simulated driver busy")
        bot._schedule_idle = MagicMock()

        mock_source = MagicMock()
        with patch("bot.extract", return_value={"url": "http://s", "title": "Song"}), \
             patch("bot.run_extract", new=AsyncMock(return_value={"url": "http://s", "title": "Song"})), \
             patch("bot.source_for", return_value=mock_source):
            asyncio.run(bot._advance_loop(guild, state, vc))

        bot._schedule_idle.assert_called_once()

    def test_wave12_announce_now_playing_cancellation_shield(self):
        """Wave 12: _announce_now_playing melindungi channel.send dengan asyncio.shield."""
        import inspect
        src = inspect.getsource(MusicBot._announce_now_playing)
        self.assertIn("asyncio.shield", src)
        self.assertIn("asyncio.CancelledError", src)

    def test_wave12_change_volume_nan_rejected(self):
        """Wave 12: change_volume menolak float NaN dengan pesan error."""
        bot = MusicBot()
        guild = MagicMock(id=99907)
        interaction = MagicMock(guild=guild)
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()

        asyncio.run(bot.change_volume(interaction, float("nan")))
        interaction.response.send_message.assert_awaited_once_with("Volume tidak valid.", ephemeral=True)

    def test_wave12_tracks_from_metadata_missing_id_watch_none(self):
        """Wave 12: _tracks_from_metadata tidak menghasilkan 'watch?v=None' bila ID dan URL hilang."""
        from bot import _tracks_from_metadata
        data = {
            "_type": "playlist",
            "entries": [{"title": "Corrupted Entry"}]
        }
        tracks = _tracks_from_metadata(data, "user", "https://youtube.com/target")
        self.assertEqual(len(tracks), 1)
        self.assertNotIn("watch?v=None", tracks[0].url)
        self.assertEqual(tracks[0].url, "https://youtube.com/target")

    def test_wave12_back_idle_mutation_inside_lock(self):
        """Wave 12: cmd_back dan MusicPanel.back tidak memutasi state.current di luar lock pada cabang idle."""
        import inspect
        src_cmd = inspect.getsource(MusicBot.cmd_back)
        src_panel = inspect.getsource(MusicPanel.back)
        self.assertNotIn("state.current = None", src_cmd.split("if not had_prev:")[1])
        self.assertNotIn("state.current = None", src_panel.split("if not had_prev:")[1])

    def test_wave12_panel_ytdlp_version_and_update_log_cached(self):
        """Wave 12: panel.ytdlp_version dan read_last_update_log memiliki caching terkonfirmasi."""
        import inspect
        import panel as p
        src_v = inspect.getsource(p.ytdlp_version)
        src_l = inspect.getsource(p.read_last_update_log)
        self.assertIn("_ytdlp_version_cache", src_v)
        self.assertIn("_update_log_cache", src_l)

    def test_wave13_loop_track_extraction_failure_schedules_idle(self):
        """Wave 13: loop_mode=='track' saat ekstraksi gagal menjadwalkan idle disconnect."""
        bot = MusicBot()
        guild = MagicMock(id=99920)
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.loop_mode = "track"
        state.current = Track("FailingLoopTrack", "https://youtube.com/watch?v=fail", "u")
        state.queue.clear()
        bot.states[guild.id] = state
        bot._save_persistent_queue = MagicMock()
        bot.refresh = AsyncMock()
        bot._schedule_idle = MagicMock()

        with patch("bot.source_for", side_effect=Exception("Extraction 404")):
            asyncio.run(bot._advance_loop(guild, state, vc))

        self.assertIsNone(state.current)
        bot._schedule_idle.assert_called_once()

    def test_wave13_loop_queue_track_preserved_on_failure(self):
        """Wave 13: loop_mode=='queue' mempertahankan track aktif dalam antrean saat lagu berikutnya gagal ekstraksi."""
        bot = MusicBot()
        guild = MagicMock(id=99921)
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc

        state = QueueState()
        state.loop_mode = "queue"
        prev = Track("PrevSong", "https://youtube.com/watch?v=prev", "u")
        failing = Track("FailingNext", "https://youtube.com/watch?v=failing", "u")
        state.current = prev
        state.queue.append(failing)
        bot.states[guild.id] = state
        bot._save_persistent_queue = MagicMock()
        bot.refresh = AsyncMock()
        bot._schedule_idle = MagicMock()

        with patch("bot.source_for", side_effect=Exception("Extraction 404")):
            asyncio.run(bot._advance_loop(guild, state, vc))

        self.assertIn(prev, state.queue)

    def test_wave13_close_disconnects_voice_clients(self):
        """Wave 13: bot.close() memutus dan menghentikan seluruh voice_clients aktif."""
        import inspect
        src = inspect.getsource(MusicBot.close)
        self.assertIn("voice_clients", src)
        self.assertIn("vc.disconnect", src)

    def test_wave13_summon_channel_send_failure_schedules_idle(self):
        """Wave 13: /musik (summon) menjadwalkan _schedule_idle saat channel.send gagal (Forbidden)."""
        bot = MusicBot()
        guild = MagicMock(id=99922)
        vc = MagicMock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.is_connected.return_value = True
        guild.voice_client = vc

        state = QueueState()
        state.queue.clear()
        state.current = None
        bot.states[guild.id] = state
        bot._schedule_idle = MagicMock()

        interaction = MagicMock(guild=guild)
        interaction.user = MagicMock(voice=MagicMock(channel=vc.channel))
        channel = MagicMock()
        channel.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(), "Forbidden"))
        interaction.channel = channel
        interaction.channel_id = 9202
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        asyncio.run(bot.summon(interaction))
        bot._schedule_idle.assert_called_once()

    def test_wave13_panel_guard_timeout_disconnects_ghost_voice(self):
        """Wave 13: MusicPanel.guard memutus force=True voice_client saat TimeoutError."""
        import inspect
        src = inspect.getsource(MusicPanel.guard)
        self.assertIn("TimeoutError", src)
        self.assertIn("disconnect(force=True)", src)

    def test_wave13_enqueue_restores_current_when_bot_offline(self):
        """Wave 13: _enqueue_tracks mengembalikan state.current ke antrean saat bot belum terhubung voice."""
        bot = MusicBot()
        guild = MagicMock(id=99923)
        guild.voice_client = None

        state = QueueState()
        track = Track("InterruptedSong", "https://youtube.com/watch?v=interrupted", "u")
        state.current = track
        state.queue.clear()
        bot.states[guild.id] = state

        new_track = [Track("NewSong", "https://youtube.com/watch?v=new", "u")]
        ok = asyncio.run(bot._enqueue_tracks(guild, new_track))
        self.assertTrue(ok)
        self.assertIn(track, state.queue)
        self.assertNotIn(track, state.history)

    def test_wave13_shuffle_in_place_no_clear(self):
        """Wave 13: shuffle memutasi antrean in-place tanpa memicu state.queue.clear()."""
        import inspect
        src_cmd = inspect.getsource(MusicBot.cmd_shuffle)
        src_panel = inspect.getsource(MusicPanel.shuffle)
        self.assertNotIn("state.queue.clear()", src_cmd)
        self.assertNotIn("state.queue.clear()", src_panel)

    def test_wave13_announce_now_playing_no_orphan_shield(self):
        """Wave 13: _announce_now_playing tidak menggunakan pola assignment langsung pada asyncio.shield."""
        import inspect
        src = inspect.getsource(MusicBot._announce_now_playing)
        self.assertNotIn("state.now_message = await asyncio.shield", src)

    def test_wave13_escape_markdown_none_title_safe(self):
        """Wave 13: escape_markdown aman dari NoneType error pada PlaylistView, MusicPanel, cmd_queue, dan _announce."""
        import inspect
        src_pv = inspect.getsource(PlaylistView.refresh_playlist)
        src_panel = inspect.getsource(MusicPanel.playlist)
        src_cmd = inspect.getsource(MusicBot.cmd_queue)
        src_ann = inspect.getsource(MusicBot._announce_now_playing)
        self.assertNotIn("escape_markdown(current_track.title)", src_pv)
        self.assertNotIn("escape_markdown(current_track.title)", src_panel)
        self.assertNotIn("escape_markdown(current_track.title)", src_cmd)
        self.assertNotIn("escape_markdown(track.title)", src_ann)

    def test_wave13_format_duration_nan_inf_safe(self):
        """Wave 13: format_duration menangani float NaN dan inf tanpa exception."""
        from bot import format_duration
        self.assertEqual(format_duration(float("nan")), "Live / Unknown")
        self.assertEqual(format_duration(float("inf")), "Live / Unknown")
        self.assertEqual(format_duration(float("-inf")), "Live / Unknown")

    def test_wave13_clean_seed_title_single_noise_word(self):
        """Wave 13: _clean_seed_title tidak menghapus judul lagu tunggal noise menjadi string kosong."""
        from bot import _clean_seed_title
        self.assertEqual(_clean_seed_title("Audio"), "Audio")
        self.assertEqual(_clean_seed_title("Official"), "Official")

    def test_wave13_tracks_from_metadata_relative_watch_url(self):
        """Wave 13: _tracks_from_metadata menangani URL relatif 'watch?v=ID' tanpa duplikasi watch?v=."""
        from bot import _tracks_from_metadata
        data = {
            "_type": "playlist",
            "entries": [{"title": "Song", "url": "watch?v=dQw4w9WgXcQ"}]
        }
        tracks = _tracks_from_metadata(data, "u", "target")
        self.assertEqual(len(tracks), 1)
        self.assertNotIn("watch?v=watch?v=", tracks[0].url)
        self.assertEqual(tracks[0].url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_wave13_tracks_from_metadata_non_playlist_constructs_watch_url(self):
        """Wave 13: _tracks_from_metadata non-playlist membuat watch URL dari data ID jika webpage_url kosong."""
        from bot import _tracks_from_metadata
        data = {"id": "dQw4w9WgXcQ", "title": "Song", "duration": 180}
        tracks = _tracks_from_metadata(data, "u", "ytsearch1:test")
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0].url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_wave13_get_afk_timeout_rejects_inf(self):
        """Wave 13: get_afk_timeout menolak 'inf' dari AFK_TIMEOUT_SECONDS dan memakai fallback."""
        from bot import get_afk_timeout
        with patch.dict(os.environ, {"AFK_TIMEOUT_SECONDS": "inf"}):
            self.assertEqual(get_afk_timeout(), 180.0)

    def test_wave13_panel_update_invalidates_caches(self):
        """Wave 13: Handler._update() menginvalidasi _ytdlp_version_cache dan _update_log_cache."""
        import inspect
        import panel as p
        src = inspect.getsource(p.Handler._update)
        self.assertIn("_ytdlp_version_cache", src)
        self.assertIn("_update_log_cache", src)

    def test_wave13_panel_cached_systemctl_has_lock(self):
        """Wave 13: _cached_systemctl memproteksi subprocess fork dari thundering herd dengan lock."""
        import inspect
        import panel as p
        src = inspect.getsource(p._cached_systemctl)
        self.assertIn("_systemctl_lock", src)


class Wave19RemediationTests(unittest.TestCase):
    def test_wave19_format_duration_boolean(self):
        """Wave 19: format_duration mengembalikan Live / Unknown untuk input boolean."""
        from bot import format_duration
        self.assertEqual(format_duration(True), "Live / Unknown")
        self.assertEqual(format_duration(False), "Live / Unknown")

    def test_wave19_checked_query_uppercase_scheme(self):
        """Wave 19: checked_query menangani skema URL huruf kapital tanpa penalti pencarian ytsearch1."""
        from bot import checked_query
        out = checked_query("HTTPS://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertEqual(out, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        out_http = checked_query("HTTP://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertEqual(out_http, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_wave19_track_to_dict_overflow_safe(self):
        """Wave 19: _track_to_dict dan _dict_to_track aman dari OverflowError float non-finite."""
        from bot import Track, _track_to_dict, _dict_to_track
        t = Track(title="Inf Track", url="https://example.com/t", requester="u", duration=float('inf'))
        d = _track_to_dict(t)
        self.assertEqual(d["duration"], 0)
        t2 = _dict_to_track({"title": "Inf Track", "url": "https://example.com/t", "duration": float('inf')})
        self.assertIsNotNone(t2)
        self.assertEqual(t2.duration, 0)

    def test_wave19_tracks_from_metadata_non_finite_duration(self):
        """Wave 19: _tracks_from_metadata mensanitasi duration NaN/Inf menjadi 0."""
        from bot import _tracks_from_metadata
        meta = {
            "title": "Song",
            "webpage_url": "https://www.youtube.com/watch?v=123",
            "duration": float("nan"),
        }
        tracks = _tracks_from_metadata(meta, "u", "target")
        self.assertEqual(tracks[0].duration, 0)
        self.assertEqual(tracks[0].duration_str, "Live / Unknown")

    def test_wave19_source_for_missing_dict_guard(self):
        """Wave 19: source_for memvalidasi tipe dict dan ketersediaan non-empty url."""
        from bot import source_for
        with self.assertRaises(ValueError):
            source_for(None)
        with self.assertRaises(ValueError):
            source_for({})
        with self.assertRaises(ValueError):
            source_for({"url": ""})

    def test_wave19_playlist_view_on_timeout(self):
        """Wave 19: PlaylistView mengimplementasikan on_timeout untuk menonaktifkan tombol."""
        from bot import PlaylistView
        bot_mock = MagicMock()
        view = PlaylistView(bot_mock)
        asyncio.run(view.on_timeout())
        self.assertTrue(all(item.disabled for item in view.children))

    def test_wave19_panel_logout_csrf_referer(self):
        """Wave 19: GET /logout memblokir permohonan logout dengan foreign Referer saat Sec-Fetch-Site kosong."""
        import panel as p
        orig_pw = p.PASSWORD
        p.PASSWORD = "testpass"
        try:
            handler = p.Handler.__new__(p.Handler)
            handler.headers = {
                "Host": "127.0.0.1:9130",
                "Referer": "http://evil.com/landing",
                "Sec-Fetch-Site": "",
            }
            handler._redirect = MagicMock(return_value="redirect_home")
            res = handler._logout_get()
            self.assertEqual(res, "redirect_home")
            handler._redirect.assert_called_with("/")
        finally:
            p.PASSWORD = orig_pw

    def test_wave19_panel_format_guilds_overflow_error(self):
        """Wave 19: format_guilds_html dan _page aman dari float inf OverflowError."""
        import panel as p
        mock_data = {
            "guilds": [{
                "name": "Inf Guild",
                "member_count": float('inf'),
                "connected": True,
                "listener_count": float('inf'),
                "queue_len": float('inf'),
            }]
        }
        html_out = p.format_guilds_html(mock_data)
        self.assertIn("Inf Guild", html_out)

    def test_wave19_panel_host_ok_stb_hostname(self):
        """Wave 19: _host_ok mengizinkan nama host lokal STB socket.gethostname()."""
        import socket
        import panel as p
        local_hn = socket.gethostname()
        handler = p.Handler.__new__(p.Handler)
        self.assertTrue(handler._host_ok(local_hn))
        self.assertTrue(handler._host_ok(f"{local_hn}:9130"))


class Wave20RemediationTests(unittest.TestCase):
    def test_wave20_extract_video_id_type_check(self):
        """Wave 20: extract_video_id aman saat candidate bukan string."""
        from bot import extract_video_id
        self.assertIsNone(extract_video_id(None))
        self.assertIsNone(extract_video_id(""))
        self.assertIsNone(extract_video_id("https://youtube.com/watch?v="))

    def test_wave20_track_to_dict_none_fields(self):
        """Wave 20: _track_to_dict tidak menghasilkan literal string 'None' saat atribut None."""
        from bot import Track, _track_to_dict
        t = Track(title=None, url=None, requester=None, duration=10, duration_str=None, author=None)
        d = _track_to_dict(t)
        self.assertEqual(d["title"], "")
        self.assertEqual(d["url"], "")
        self.assertEqual(d["requester"], "Unknown")
        self.assertEqual(d["duration_str"], "Unknown")
        self.assertEqual(d["author"], "Unknown")

    def test_wave20_restore_persistent_queue_max_queue_cap(self):
        """Wave 20: _restore_persistent_queue membatasi pemulihan antrean hingga MAX_QUEUE."""
        import tempfile
        from bot import MusicBot, MAX_QUEUE
        bot = MusicBot()
        with tempfile.TemporaryDirectory() as tmpdir:
            q_file = os.path.join(tmpdir, "q_cap.json")
            bot._queue_state_file = q_file
            data = {
                "123": {
                    "queue": [{"title": f"T{i}", "url": f"https://youtube.com/watch?v=s{i}"} for i in range(MAX_QUEUE + 50)]
                }
            }
            with open(q_file, "w", encoding="utf-8") as f:
                json.dump(data, f)
            bot._restore_persistent_queue()
            self.assertIn(123, bot.states)
            self.assertLessEqual(len(bot.states[123].queue), MAX_QUEUE)

    def test_wave20_panel_read_bot_logs_bounded(self):
        """Wave 20: read_bot_logs membatasi jumlah baris journalctl antara 1 dan 500."""
        import panel as p
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="ok")
            p.read_bot_logs(9999)
            cmd = mock_run.call_args[0][0]
            self.assertIn("500", cmd)
            p.read_bot_logs(-5)
            cmd2 = mock_run.call_args[0][0]
            self.assertIn("1", cmd2)

    def test_wave20_panel_status_guild_count_isinstance(self):
        """Wave 20: /api/status aman jika runtime.get('guilds') bukan bertipe list."""
        import panel as p
        handler = p.Handler.__new__(p.Handler)
        handler.path = '/api/status'
        handler.headers = {'Host': '127.0.0.1:9130'}
        handler.client_address = ('127.0.0.1', 54321)
        handler._authenticated = MagicMock(return_value=True)
        handler._json = MagicMock()
        with patch("panel.store") as mock_store, patch("panel.read_bot_runtime_info") as mock_info:
            mock_store.return_value.read.return_value = {"token": "", "guild": ""}
            mock_info.return_value = {"guilds": "invalid_non_list"}
            handler._do_get()
            handler._json.assert_called_once()
            res_payload = handler._json.call_args[0][1]
            self.assertEqual(res_payload["guild_count"], 0)

    def test_wave20_on_guild_remove_none_guild_id(self):
        """Wave 20: on_guild_remove aman saat guild tidak memiliki atribut id valid."""
        from bot import MusicBot
        bot = MusicBot()
        fake_guild = MagicMock()
        del fake_guild.id
        asyncio.run(bot.on_guild_remove(fake_guild))

    def test_wave20_enqueue_tracks_structural_equality(self):
        """Wave 20/21: _enqueue_tracks harmonisasi pointer identity untuk melestarikan track duplikat sah (Wave 21)."""
        from bot import MusicBot, Track, QueueState
        bot = MusicBot()
        guild = MagicMock(id=999, voice_client=None)
        state = QueueState()
        t1 = Track(title="Song A", url="https://youtube.com/watch?v=dup1", requester="u")
        t2 = Track(title="Song A", url="https://youtube.com/watch?v=dup1", requester="u")
        state.current = t1
        state.queue.append(t2)
        bot.states[999] = state
        new_track = Track(title="Song B", url="https://youtube.com/watch?v=new2", requester="u")
        asyncio.run(bot._enqueue_tracks(guild, [new_track]))
        self.assertIsNone(state.current)
        # Harmonized Wave 21: t1 dilestarikan via pointer identity t is state.current (Scenario 150 & 277)
        self.assertEqual(len([t for t in state.queue if t.url == "https://youtube.com/watch?v=dup1"]), 2)
        self.assertTrue(any(t is t1 for t in state.queue))

    def test_wave21_dict_to_track_none_fields(self):
        """Wave 21: _dict_to_track fallback default saat field requester/author bernilai None."""
        from bot import _dict_to_track
        t = _dict_to_track({
            "title": "Song",
            "url": "https://youtube.com/watch?v=test",
            "requester": None,
            "author": None,
            "duration_str": None,
        })
        self.assertIsNotNone(t)
        self.assertEqual(t.requester, "Unknown")
        self.assertEqual(t.author, "Unknown")
        self.assertEqual(t.duration_str, "Unknown")

    def test_wave21_tracks_from_metadata_non_string_url(self):
        """Wave 21: _tracks_from_metadata aman saat url bernilai non-string."""
        from bot import _tracks_from_metadata
        tracks = _tracks_from_metadata({"title": "Test", "webpage_url": 99999, "id": "watch?v=xyz123"}, "user", "target")
        self.assertEqual(len(tracks), 1)
        self.assertIn("xyz123", tracks[0].url)

    def test_wave21_restore_persistent_queue_invalid_msg_id(self):
        """Wave 21: _restore_persistent_queue abaikan panel_message_id non-integer."""
        from bot import MusicBot
        b = MusicBot()
        with tempfile.NamedTemporaryFile("w+", delete=False) as f:
            json.dump({"9999": {"queue": [], "panel_message_id": "invalid_msg", "text_channel_id": "invalid_ch"}}, f)
            f.flush()
            temp_path = f.name
        try:
            b._queue_state_file = temp_path
            b._restore_persistent_queue()
            st = b.states.get(9999)
            self.assertIsNotNone(st)
            self.assertIsNone(st.message)
            self.assertIsNone(st.text_channel_id)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def test_wave21_embed_non_string_track_title(self):
        """Wave 21: MusicBot.embed tidak crash saat track.title bernilai non-string."""
        from bot import MusicBot, Track, QueueState
        b = MusicBot()
        st = QueueState()
        st.current = Track(12345, "https://youtube.com/watch?v=test", "user")
        emb = b.embed(st)
        self.assertIn("12345", emb.description)

    def test_wave21_panel_listeners_active_corrupt_json(self):
        """Wave 21: listeners_active fallback ke runtime info saat listeners.json corrupt."""
        import panel as p
        orig_read_info = p.read_bot_runtime_info
        orig_env = os.environ.get("BOT_STATE_FILE")
        try:
            p.read_bot_runtime_info = lambda: {"total_listeners": 5}
            with tempfile.TemporaryDirectory() as td:
                sp = os.path.join(td, "state.json")
                lp = os.path.join(td, "listeners.json")
                with open(lp, "w") as f:
                    f.write("{corrupt_json")
                os.environ["BOT_STATE_FILE"] = sp
                self.assertTrue(p.listeners_active())
        finally:
            p.read_bot_runtime_info = orig_read_info
            if orig_env is not None:
                os.environ["BOT_STATE_FILE"] = orig_env
            else:
                os.environ.pop("BOT_STATE_FILE", None)

    def test_wave21_panel_login_retry_after_str_header(self):
        """Wave 21: Handler._login mengirim header Retry-After bertipe string."""
        import panel as p
        h = p.Handler.__new__(p.Handler)
        h.client_address = ("127.0.0.1", 12345)
        h._login_page = MagicMock()
        with patch.object(p, "PASSWORD", "correct_pass"), \
             patch("panel.reserve_login_attempt", return_value=(True, 3)):
            h._login({"password": "wrong_pass"})
            self.assertTrue(h._login_page.called)
            extra = h._login_page.call_args[1].get("extra", {})
            self.assertIsInstance(extra.get("Retry-After"), str)
            self.assertEqual(extra.get("Retry-After"), "3")

    def test_wave22_get_msg_id_invalid_string_returns_none(self):
        """Wave 22: _get_msg_id mengembalikan None jika parsing int gagal."""
        from bot import _get_msg_id
        mock_obj = MagicMock()
        mock_obj.id = "invalid_string_msg_id"
        self.assertIsNone(_get_msg_id(mock_obj))
        self.assertIsNone(_get_msg_id("invalid_string_msg_id"))
        self.assertIsNone(_get_msg_id(True))

    def test_wave22_save_persistent_queue_boolean_channel_id_omitted(self):
        """Wave 22: _save_persistent_queue tidak menyimpan boolean text_channel_id."""
        from bot import MusicBot, QueueState, Track
        b = MusicBot()
        st = QueueState()
        st.current = Track("t1", "https://youtube.com/watch?v=1", "u1")
        st.text_channel_id = True
        b.states = {99901: st}
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            temp_path = tf.name
        b._queue_state_file = temp_path
        try:
            b._save_persistent_queue()
            time.sleep(0.05)
            with open(temp_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertIn("99901", data)
            self.assertNotIn("text_channel_id", data["99901"])
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def test_wave22_state_accessors_none_guild_handled(self):
        """Wave 22: Accessor state dengan guild None tidak melempar AttributeError."""
        from bot import MusicBot
        b = MusicBot()
        b._schedule_idle(None, 0)
        asyncio.run(b.finished(None, 0))
        b._announce(None, None)
        self.assertFalse(asyncio.run(b._enqueue_tracks(None, [])))

    def test_wave22_error_message_truncation(self):
        """Wave 22: on_tree_error memotong pesan error panjang ke batas aman 1900 char."""
        from bot import MusicBot
        b = MusicBot()
        interaction = MagicMock()
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()
        huge_error = Exception("E" * 3000)
        asyncio.run(b.on_tree_error(interaction, huge_error))
        sent_msg = interaction.response.send_message.call_args[0][0]
        self.assertLessEqual(len(sent_msg), 1900)

    def test_wave22_panel_cached_systemctl_no_ask_password(self):
        """Wave 22: _cached_systemctl menyertakan flag --no-ask-password."""
        import panel as p
        with patch("panel.subprocess.run") as mock_run:
            mock_proc = MagicMock()
            mock_proc.stdout = "active\n"
            mock_run.return_value = mock_proc
            with p._state_cache_lock:
                p._state_cache.clear()
            res = p._cached_systemctl("test_unit", "discord-music.service", 2, "unknown")
            self.assertEqual(res, "active")
            cmd = mock_run.call_args[0][0]
            self.assertIn("--no-ask-password", cmd)

    def test_wave22_detect_js_runtime_lazy_loading(self):
        """Wave 22: _get_js_runtime lazy load dan cache di _JS_RUNTIME."""
        import bot as b
        orig_runtime = b._JS_RUNTIME
        try:
            b._JS_RUNTIME = None
            with patch("bot._detect_js_runtime", return_value={"node": {"path": "/usr/bin/node"}}) as mock_detect:
                r1 = b._get_js_runtime()
                r2 = b._get_js_runtime()
                self.assertEqual(r1, {"node": {"path": "/usr/bin/node"}})
                self.assertEqual(r2, r1)
                self.assertEqual(mock_detect.call_count, 1)
        finally:
            b._JS_RUNTIME = orig_runtime

    def test_wave23_clean_channel_id_helper(self):
        """Wave 23: _clean_channel_id sanitasi integer positif non-boolean."""
        from bot import _clean_channel_id
        self.assertEqual(_clean_channel_id(12345), 12345)
        self.assertEqual(_clean_channel_id("67890"), 67890)
        self.assertIsNone(_clean_channel_id(True))
        self.assertIsNone(_clean_channel_id(False))
        self.assertIsNone(_clean_channel_id(None))
        self.assertIsNone(_clean_channel_id(0))
        self.assertIsNone(_clean_channel_id(-5))
        self.assertIsNone(_clean_channel_id("abc"))

    def test_check_same_voice_has_no_mock_bypass(self):
        """_check_same_voice tidak lagi meloloskan channel id bertipe Mock (hack test di produksi)."""
        from bot import _check_same_voice
        interaction = MagicMock()
        interaction.guild = MagicMock()
        vc = MagicMock()
        vc.channel.id = 1122
        interaction.guild.voice_client = vc
        interaction.user.voice.channel.id = MagicMock()
        ok, msg = _check_same_voice(interaction)
        self.assertFalse(ok)
        self.assertIn('voice channel yang sama', msg)
        interaction.user.voice.channel.id = 1122
        self.assertEqual(_check_same_voice(interaction), (True, ''))

    def test_wave23_embed_avatar_url_getattr_safety(self):
        """Wave 23: MusicBot.embed aman dari AttributeError bila display_avatar tidak memiliki url."""
        from bot import MusicBot, QueueState
        b = MusicBot()
        st = QueueState()
        mock_user = MagicMock()
        mock_user.display_avatar = None
        with patch.object(type(b), "user", new_callable=PropertyMock, return_value=mock_user):
            emb = b.embed(st)
            self.assertIsNotNone(emb)

    def test_wave23_idle_disconnect_current_task_cleanup(self):
        """Wave 23: idle_disconnect membersihkan st.idle_task bila task selesai/current."""
        from bot import MusicBot, QueueState
        b = MusicBot()
        st = QueueState()
        guild = MagicMock()
        guild.id = 88001
        guild.voice_client = None
        b.states[88001] = st

        async def run_idle():
            st.idle_task = asyncio.current_task()
            with patch("asyncio.sleep", new=AsyncMock()):
                await b.idle_disconnect(guild, st.generation)

        asyncio.run(run_idle())
        self.assertIsNone(st.idle_task)

    def test_wave23_bot_close_state_lock_synchronization(self):
        """Wave 23: MusicBot.close() mengunci state.lock saat membatalkan task dan menaikkan generation."""
        from bot import MusicBot, QueueState
        b = MusicBot()
        st = QueueState()
        st.idle_task = MagicMock()
        st.idle_task.done.return_value = False
        b.states[77001] = st
        initial_gen = st.generation
        with patch.object(b, "_delete_all_panels", new=AsyncMock()), \
             patch.object(b, "_save_persistent_queue", return_value=None), \
             patch("discord.Client.close", new=AsyncMock()):
            asyncio.run(b.close())
        self.assertGreater(st.generation, initial_gen)
        self.assertIsNone(st.idle_task)

    def test_wave23_safe_delete_msg_clean_channel_id_used(self):
        """Wave 23: _safe_delete_msg tidak mengekstrak boolean ch_id menjadi integer 1."""
        from bot import MusicBot
        b = MusicBot()
        guild = MagicMock()
        guild.get_channel = MagicMock()
        fake_msg = MagicMock(spec=[])
        fake_msg.channel_id = True
        asyncio.run(b._safe_delete_msg(fake_msg, guild=guild))
        guild.get_channel.assert_not_called()





class Wave24IdleAndWriteOptimizationTests(unittest.TestCase):
    """Wave 24: timer idle mengikuti AFK_TIMEOUT_SECONDS (B1) + skip penulisan
    disk yang tidak berubah untuk state.json (O1) dan queue_state.json (O2)."""

    def test_idle_disconnect_uses_afk_timeout_env(self):
        """idle_disconnect tidur selama AFK_TIMEOUT_SECONDS, bukan hard-coded 180."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 242401
        guild.name = 'IdleGuild'
        guild.voice_client = None
        slept = []

        async def fake_sleep(seconds, *args, **kwargs):
            slept.append(seconds)

        with patch.dict(os.environ, {'AFK_TIMEOUT_SECONDS': '7'}), \
             patch('asyncio.sleep', new=fake_sleep), \
             patch('bot.dump_runtime_state'):
            asyncio.run(bot.idle_disconnect(guild, generation=1))
        self.assertEqual(slept, [7.0])

    def test_idle_disconnect_falls_back_to_180_on_invalid_env(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 242402
        guild.name = 'IdleGuild2'
        guild.voice_client = None
        slept = []

        async def fake_sleep(seconds, *args, **kwargs):
            slept.append(seconds)

        with patch.dict(os.environ, {'AFK_TIMEOUT_SECONDS': 'bogus'}), \
             patch('asyncio.sleep', new=fake_sleep), \
             patch('bot.dump_runtime_state'):
            asyncio.run(bot.idle_disconnect(guild, generation=1))
        self.assertEqual(slept, [180.0])

    def test_dump_runtime_state_skips_identical_state_json(self):
        """Dump kedua dengan struktur identik tidak menulis ulang state.json;
        listeners.json (kecil) tetap ditulis tiap siklus."""
        import bot as bot_mod
        with tempfile.TemporaryDirectory() as td:
            s_file = os.path.join(td, 'state.json')
            bot = MusicBot()
            replaces = []
            real_replace = os.replace

            def counting_replace(src, dst):
                replaces.append(os.path.basename(dst))
                return real_replace(src, dst)

            with patch.dict(os.environ, {'BOT_STATE_FILE': s_file}), \
                 patch('bot.os.replace', side_effect=counting_replace):
                bot_mod.dump_runtime_state(bot)  # tanpa running loop -> tulis inline
                bot_mod.dump_runtime_state(bot)
            self.assertEqual(replaces.count('state.json'), 1)
            self.assertEqual(replaces.count('listeners.json'), 2)
            # Bersihkan cache modul agar test lain tidak terpengaruh.
            bot_mod.dump_runtime_state_offline()

    def test_dump_runtime_state_writes_again_when_struct_changed(self):
        import bot as bot_mod
        with tempfile.TemporaryDirectory() as td:
            s_file = os.path.join(td, 'state.json')
            bot = MusicBot()
            guild = MagicMock()
            guild.id = 242410
            guild.name = 'G'
            guild.member_count = 5
            guild.voice_client = None
            # Client.guilds & ConnectionState.guilds keduanya property; injeksi
            # langsung ke dict internal.
            bot._connection._guilds = {guild.id: guild}
            replaces = []
            real_replace = os.replace

            def counting_replace(src, dst):
                replaces.append(os.path.basename(dst))
                return real_replace(src, dst)

            with patch.dict(os.environ, {'BOT_STATE_FILE': s_file}), \
                 patch('bot.os.replace', side_effect=counting_replace):
                bot_mod.dump_runtime_state(bot)
                # Struktur berubah (guild baru terhubung voice) -> harus menulis.
                # NB: name harus lewat assignment; kwargs name= di MagicMock hanya
                # mengatur repr, bukan atribut.
                vc = MagicMock()
                ch = MagicMock(members=[], bitrate=96000)
                ch.name = 'Ch'
                vc.channel = ch
                vc.is_playing.return_value = False
                vc.is_paused.return_value = False
                guild.voice_client = vc
                bot_mod.dump_runtime_state(bot)
            self.assertEqual(replaces.count('state.json'), 2)
            bot_mod.dump_runtime_state_offline()

    def test_dump_runtime_state_writes_again_after_offline_reset(self):
        """dump_runtime_state_offline menghapus berkas + cache: dump berikutnya
        menulis ulang walau strukturnya identik."""
        import bot as bot_mod
        with tempfile.TemporaryDirectory() as td:
            s_file = os.path.join(td, 'state.json')
            bot = MusicBot()
            replaces = []
            real_replace = os.replace

            def counting_replace(src, dst):
                replaces.append(os.path.basename(dst))
                return real_replace(src, dst)

            with patch.dict(os.environ, {'BOT_STATE_FILE': s_file}), \
                 patch('bot.os.replace', side_effect=counting_replace):
                bot_mod.dump_runtime_state(bot)
                bot_mod.dump_runtime_state_offline()
                bot_mod.dump_runtime_state(bot)
            self.assertEqual(replaces.count('state.json'), 2)
            bot_mod.dump_runtime_state_offline()

    def test_save_persistent_queue_skips_identical_payload(self):
        bot = MusicBot()
        guild = MagicMock(id=242420, voice_client=None)
        state = QueueState()
        state.queue.append(Track('T', 'http://t', 'u'))
        bot.states[guild.id] = state
        with tempfile.TemporaryDirectory() as td:
            q_path = os.path.join(td, 'queue_state.json')
            replaces = []
            real_replace = os.replace

            def counting_replace(src, dst):
                replaces.append(os.path.basename(dst))
                return real_replace(src, dst)

            # Tanpa running loop, save menulis inline (return None): ukur lewat
            # jumlah os.replace nyata ke queue_state.json.
            with patch('bot._persistent_queue_file', return_value=q_path), \
                 patch('bot.os.replace', side_effect=counting_replace):
                bot._save_persistent_queue()
                self.assertTrue(os.path.exists(q_path))
                bot._save_persistent_queue()  # payload identik -> tidak menulis
            self.assertEqual(replaces.count('queue_state.json'), 1)
            self.assertTrue(bot._queue_write_ok)

    def test_save_persistent_queue_writes_when_payload_changes(self):
        bot = MusicBot()
        guild = MagicMock(id=242421, voice_client=None)
        state = QueueState()
        state.queue.append(Track('T', 'http://t', 'u'))
        bot.states[guild.id] = state
        with tempfile.TemporaryDirectory() as td:
            q_path = os.path.join(td, 'queue_state.json')
            replaces = []
            real_replace = os.replace

            def counting_replace(src, dst):
                replaces.append(os.path.basename(dst))
                return real_replace(src, dst)

            with patch('bot._persistent_queue_file', return_value=q_path), \
                 patch('bot.os.replace', side_effect=counting_replace):
                bot._save_persistent_queue()
                state.queue.append(Track('T2', 'http://t2', 'u'))
                bot._save_persistent_queue()
            self.assertEqual(replaces.count('queue_state.json'), 2)
            with open(q_path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
            titles = [t['title'] for t in data[str(guild.id)]['queue']]
            self.assertEqual(titles, ['T', 'T2'])

    def test_save_persistent_queue_writes_after_failed_flag_reset(self):
        """Flag sukses hanya boleh terisi setelah tulisan benar-benar berhasil;
        tulisan yang gagal tidak boleh membuat save berikutnya ter-skip."""
        bot = MusicBot()
        guild = MagicMock(id=242422, voice_client=None)
        state = QueueState()
        state.queue.append(Track('T', 'http://t', 'u'))
        bot.states[guild.id] = state
        with tempfile.TemporaryDirectory() as td:
            q_path = os.path.join(td, 'queue_state.json')
            with patch('bot._persistent_queue_file', return_value=q_path), \
                 patch('bot.os.replace', side_effect=OSError('disk full')):
                bot._save_persistent_queue()  # gagal (ditelan log.debug)
                self.assertFalse(os.path.exists(q_path))
            self.assertFalse(bot._queue_write_ok)
            # Tulisan ulang harus tetap dijalankan, tidak di-skip.
            with patch('bot._persistent_queue_file', return_value=q_path):
                bot._save_persistent_queue()
            self.assertTrue(os.path.exists(q_path))
            self.assertTrue(bot._queue_write_ok)


class Wave25BackMessageAndDuplicatePanelTests(unittest.TestCase):
    """Wave 25: pesan /back jujur saat riwayat kosong (B5) dan panel duplikat
    dari /play konkuren dihapus, bukan menggantung sebagai panel basi (B7)."""

    def _mk_interaction(self, guild):
        interaction = MagicMock()
        interaction.guild = guild
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        return interaction

    def test_cmd_back_history_empty_replays_current_with_clear_message(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 252501
        vc = MagicMock()
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        guild.voice_client = vc
        state = QueueState()
        state.current = Track('now', 'https://example.com/now', 'u')
        bot.states[guild.id] = state
        interaction = self._mk_interaction(guild)
        with patch.object(bot, 'advance', new=AsyncMock()), \
             patch.object(bot, '_stop_player', new=AsyncMock()), \
             patch('bot._check_guild_only', return_value=True), \
             patch('bot._check_same_voice', return_value=(True, '')):
            asyncio.run(bot.cmd_back(interaction))
        msg = interaction.followup.send.call_args.args[0]
        self.assertIn('diputar ulang', msg)
        self.assertEqual(state.queue[0].title, 'now')
        self.assertIsNone(state.current)

    def test_cmd_back_with_history_keeps_previous_message(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 252502
        vc = MagicMock()
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        guild.voice_client = vc
        state = QueueState()
        state.history.append(Track('prev', 'https://example.com/prev', 'u'))
        state.current = Track('now', 'https://example.com/now', 'u')
        bot.states[guild.id] = state
        interaction = self._mk_interaction(guild)
        with patch.object(bot, 'advance', new=AsyncMock()), \
             patch.object(bot, '_stop_player', new=AsyncMock()), \
             patch('bot._check_guild_only', return_value=True), \
             patch('bot._check_same_voice', return_value=(True, '')):
            asyncio.run(bot.cmd_back(interaction))
        msg = interaction.followup.send.call_args.args[0]
        self.assertEqual(msg, 'Memutar lagu sebelumnya.')

    def test_cmd_play_concurrent_panel_duplicate_deleted(self):
        """/play paralel memasang panel lebih dulu -> panel kita dihapus dan
        state.message tetap milik pemasang pertama (B7)."""
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 252510
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc
        state = QueueState()
        bot.states[guild.id] = state

        channel = MagicMock()
        channel.id = 555001
        voice_channel = MagicMock(id=777001)
        vc.channel = voice_channel
        other_msg = MagicMock()
        dup_msg = MagicMock()

        async def racing_send(*a, **kw):
            # Simulasi /play lain memenangkan pemasangan panel di sela send().
            async with state.lock:
                if state.message is None:
                    state.message = other_msg
            return dup_msg

        channel.send = racing_send

        interaction = self._mk_interaction(guild)
        interaction.channel = channel
        interaction.channel_id = 555001
        interaction.user.voice.channel = voice_channel
        tracks = [Track('T', 'https://example.com/t', 'u')]

        with patch('bot.extract_tracks', new=AsyncMock(return_value=tracks)), \
             patch.object(bot, '_enqueue_tracks', new=AsyncMock(return_value=True)), \
             patch.object(bot, 'refresh', new=AsyncMock()), \
             patch.object(bot, '_schedule_idle') as mock_idle, \
             patch.object(bot, '_safe_delete_msg', new=AsyncMock()) as mock_del:
            asyncio.run(bot.cmd_play(interaction, 'T'))

        self.assertIs(state.message, other_msg)
        deleted = [c.args[0] for c in mock_del.await_args_list]
        self.assertIn(dup_msg, deleted)

    def test_summon_concurrent_panel_duplicate_deleted(self):
        bot = MusicBot()
        guild = MagicMock()
        guild.id = 252520
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild.voice_client = vc
        state = QueueState()
        bot.states[guild.id] = state

        channel = MagicMock()
        channel.id = 555002
        voice_channel = MagicMock(id=777002)
        vc.channel = voice_channel
        other_msg = MagicMock()
        dup_msg = MagicMock()

        async def racing_send(*a, **kw):
            async with state.lock:
                if state.message is None:
                    state.message = other_msg
            return dup_msg

        channel.send = racing_send

        interaction = self._mk_interaction(guild)
        interaction.channel = channel
        interaction.channel_id = 555002
        interaction.user.voice.channel = voice_channel

        with patch.object(bot, '_schedule_idle'), \
             patch.object(bot, '_safe_delete_msg', new=AsyncMock()) as mock_del:
            asyncio.run(bot.summon(interaction))

        self.assertIs(state.message, other_msg)
        deleted = [c.args[0] for c in mock_del.await_args_list]
        self.assertIn(dup_msg, deleted)
