"""
The MIT License (MIT)

Copyright (c) 2021-present Dolfies and contributors

Permission is hereby granted, free of charge, to any person obtaining a
copy of this software and associated documentation files (the "Software"),
to deal in the Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, sublicense,
and/or sell copies of the Software, and to permit persons to whom the
Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS
OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.
"""

from __future__ import annotations

import asyncio
import io
import struct
import types
import unittest

import nacl.secret  # type: ignore

from discord.gateway import DiscordVoiceWebSocket
from discord.stream_client import StreamClient, StreamConnectionState
from discord.video_player import (
    FFmpegMediaStreamer,
    H264AccessUnitReader,
    LoopingSlateStreamer,
    MediaProbeInfo,
    MediaTransportEncryptor,
    RtpMediaSender,
    StreamOptions,
    default_media_codecs,
    generate_slate_frames,
    iter_ivf_frames,
    packetize_h264_nalus,
    packetize_vp8_frame,
    split_annex_b_nalus,
)
from discord.voice_media import VoiceCodec
from discord.voice_state import VoiceConnectionState


class VideoStreamingTests(unittest.TestCase):
    def test_split_annex_b_nalus_mixed_start_codes(self) -> None:
        sps = b'\x67\x42\x00\x1f'
        pps = b'\x68\xce\x3c\x80'
        idr = b'\x65\x88\x84\x00\x10'
        bitstream = b'\x00\x00\x00\x01' + sps + b'\x00\x00\x01' + pps + b'\x00\x00\x00\x01' + idr
        self.assertEqual(split_annex_b_nalus(bitstream), [sps, pps, idr])

    def test_h264_access_unit_reader_groups_sps_pps_with_idr(self) -> None:
        aud = b'\x09\xf0'
        sps = b'\x67\x42\x00\x1f'
        pps = b'\x68\xce\x3c\x80'
        idr = b'\x65\x88\x84\x00\x11'
        p_frame = b'\x41\x9a\x22\x33'
        stream = io.BytesIO(
            b'\x00\x00\x00\x01'
            + aud
            + b'\x00\x00\x00\x01'
            + sps
            + b'\x00\x00\x00\x01'
            + pps
            + b'\x00\x00\x00\x01'
            + idr
            + b'\x00\x00\x00\x01'
            + aud
            + b'\x00\x00\x00\x01'
            + p_frame
        )
        frames = list(H264AccessUnitReader(stream, read_size=13))
        self.assertEqual(len(frames), 2)
        self.assertEqual(split_annex_b_nalus(frames[0]), [sps, pps, idr])
        self.assertEqual(split_annex_b_nalus(frames[1]), [p_frame])

    def test_h264_access_unit_reader_without_aud(self) -> None:
        sps = b'\x67\x42\x00\x1f'
        pps = b'\x68\xce\x3c\x80'
        idr = b'\x65\x88\x84\x00\x11'
        p_frame = b'\x41\x9a\x22\x33'
        stream = io.BytesIO(
            b'\x00\x00\x00\x01'
            + sps
            + b'\x00\x00\x00\x01'
            + pps
            + b'\x00\x00\x00\x01'
            + idr
            + b'\x00\x00\x00\x01'
            + p_frame
        )
        frames = list(H264AccessUnitReader(stream, read_size=16))
        self.assertEqual(len(frames), 2)
        self.assertEqual(split_annex_b_nalus(frames[0]), [sps, pps, idr])
        self.assertEqual(split_annex_b_nalus(frames[1]), [p_frame])

    def test_packetize_h264_single_and_fua(self) -> None:
        sps = b'\x67\x42\x00\x1f'
        big_idr = bytes([0x65]) + bytes(range(256)) * 11
        packets = packetize_h264_nalus([b'\x09\xf0', sps, big_idr], mtu=1200)
        self.assertGreaterEqual(len(packets), 4)
        self.assertEqual(packets[0], (sps, False))

        fu_packets = packets[1:]
        self.assertEqual(fu_packets[0][0][0] & 0x1F, 28)
        self.assertTrue(fu_packets[0][0][1] & 0x80)
        self.assertFalse(fu_packets[0][1])
        self.assertTrue(fu_packets[-1][0][1] & 0x40)
        self.assertTrue(fu_packets[-1][1])

        reassembled = bytes([big_idr[0]]) + b''.join(p[2:] for p, _ in fu_packets)
        self.assertEqual(reassembled, big_idr)

    def test_ivf_and_vp8_packetizer(self) -> None:
        header = b'DKIF' + struct.pack('<HHIHHIIII', 0, 32, 0x30385056, 640, 360, 30, 1, 2, 0)
        f1 = b'\x10' * 100
        f2 = b'\x20' * 2500
        buf = io.BytesIO(
            header
            + struct.pack('<IQ', len(f1), 0)
            + f1
            + struct.pack('<IQ', len(f2), 1)
            + f2
        )
        frames = list(iter_ivf_frames(buf))
        self.assertEqual(frames, [(f1, 0), (f2, 1)])

        packets = packetize_vp8_frame(f2, picture_id=0x1234, mtu=1200)
        self.assertEqual(len(packets), 3)
        self.assertEqual(packets[0][0][0], 0x90)
        self.assertEqual(packets[0][0][1], 0x80)
        self.assertEqual(packets[0][0][2:4], bytes((0x92, 0x34)))
        self.assertFalse(packets[0][1])
        self.assertEqual(packets[-1][0][0], 0x80)
        self.assertTrue(packets[-1][1])
        self.assertEqual(b''.join(p[4:] for p, _ in packets), f2)

    def test_transport_encryptor_rtpsize_roundtrip(self) -> None:
        key = list(range(32))
        enc = MediaTransportEncryptor(key, 'aead_xchacha20_poly1305_rtpsize')
        header = struct.pack('>BBHII', 0x90, 0xE5, 42, 90000, 123456) + b'\xbe\xde\x00\x01'
        payload = b'\x51\x00\x00\x00' + b'video-frame-bytes'

        wire1 = enc.encrypt_packet(header, payload)
        wire2 = enc.encrypt_packet(header, payload)
        self.assertNotEqual(wire1[-4:], wire2[-4:])
        self.assertEqual(wire1[: len(header)], header)

        nonce_suffix = wire1[-4:]
        ciphertext = wire1[len(header) : -4]
        nonce = nonce_suffix + b'\x00' * 20
        box = nacl.secret.Aead(bytes(key))
        decrypted = box.decrypt(ciphertext, header, nonce)
        self.assertEqual(decrypted, payload)

    def test_default_media_codecs_and_options(self) -> None:
        codecs = default_media_codecs('h.264', include_fallbacks=True)
        self.assertEqual(codecs[0], VoiceCodec.opus(priority=1000, payload_type=120))
        self.assertEqual(codecs[1].name, 'H264')
        self.assertEqual(codecs[1].payload_type, 101)
        self.assertEqual(codecs[2].name, 'VP8')
        opts = StreamOptions(codec='vp8', bitrate_kbps=1500, max_bitrate_kbps=1000)
        self.assertEqual(opts.codec, 'VP8')
        self.assertEqual(opts.max_bitrate_kbps, 1500)

    def test_stream_connection_state_dave_group_id(self) -> None:
        fake_stream = types.SimpleNamespace(
            key='guild:1:2:3',
            rtc_server_id=123456789012345678,
            rtc_channel_id=234567890123456789,
        )
        fake_vc = types.SimpleNamespace(session_id='sess-abc', channel=types.SimpleNamespace(id=999))
        fake_client = types.SimpleNamespace(
            voice_client=fake_vc,
            channel=types.SimpleNamespace(id=999),
            guild=None,
            user=types.SimpleNamespace(id=111),
            supported_modes=StreamClient.supported_modes,
            video_streams=(),
            codecs=(),
            loop=None,
            stop=lambda: None,
            cleanup=lambda: None,
        )
        scs = StreamConnectionState(fake_client, fake_stream)  # type: ignore[arg-type]
        try:
            self.assertEqual(scs.server_id, 123456789012345678)
            self.assertEqual(scs.channel_id, 234567890123456789)
            self.assertEqual(scs.dave_group_id, 123456789012345677)
        finally:
            scs._stop_socket_reader()

    def test_ffmpeg_omits_reconnect_for_hls_playlists(self) -> None:
        dummy_sender = RtpMediaSender(object(), codec='H264', fps=25)
        hls = FFmpegMediaStreamer('https://example.com/live/cam.m3u8?token=abc', dummy_sender)
        hls_args = hls._build_common_input_args(is_network=True)
        self.assertNotIn('-reconnect', hls_args)
        self.assertNotIn('-reconnect_streamed', hls_args)
        self.assertIn('-reconnect_on_network_error', hls_args)
        self.assertIn('-rw_timeout', hls_args)

        direct = FFmpegMediaStreamer('https://example.com/live/stream.ts', dummy_sender)
        direct_args = direct._build_common_input_args(is_network=True)
        self.assertIn('-reconnect', direct_args)
        self.assertIn('-reconnect_streamed', direct_args)

    def test_ffmpeg_separate_audio_source(self) -> None:
        opts = StreamOptions(audio_source='https://example.com/audio/live.m3u8', codec='H264', fps=25)
        sender = RtpMediaSender(object(), codec='H264', fps=25)
        streamer = FFmpegMediaStreamer('https://example.com/video/stream.ts', sender, opts)
        video_args = streamer._build_video_cmd(is_network=True)
        audio_args = streamer._build_audio_cmd(is_network=True, source=opts.audio_source)
        self.assertIn('-reconnect', video_args)
        self.assertNotIn('-reconnect', audio_args)
        self.assertIn('https://example.com/audio/live.m3u8', audio_args)

    def test_match_source_live_edge_and_single_process_av(self) -> None:
        opts = StreamOptions(width=1920, height=1080, fps=60, match_source=True, live_start_index=-1)
        sender = RtpMediaSender(object(), codec='H264', fps=60)
        streamer = FFmpegMediaStreamer('https://example.com/live/tv.m3u8', sender, opts)
        streamer._apply_probe(MediaProbeInfo(has_video=True, has_audio=True, width=1280, height=720, fps=30.0))

        self.assertEqual(streamer.effective_width, 1280)
        self.assertEqual(streamer.effective_height, 720)
        self.assertEqual(streamer.effective_fps, 30.0)
        cmd = streamer._build_video_cmd(is_network=True, audio_tcp_port=45678)
        self.assertIn('-live_start_index', cmd)
        self.assertEqual(cmd[cmd.index('-live_start_index') + 1], '-1')
        self.assertNotIn('-r', cmd)
        self.assertIn('tcp://127.0.0.1:45678', cmd)

        # Downscale sources exceeding the configured cap while preserving aspect ratio.
        streamer._apply_probe(MediaProbeInfo(has_video=True, has_audio=False, width=3840, height=2160, fps=120.0))
        self.assertEqual(streamer.effective_width, 1920)
        self.assertEqual(streamer.effective_height, 1080)
        self.assertEqual(streamer.effective_fps, 60.0)
        cmd_4k = streamer._build_video_cmd(is_network=True)
        self.assertIn('-r', cmd_4k)
        self.assertEqual(cmd_4k[cmd_4k.index('-r') + 1], '60')

    def test_dave_transition_compatibility(self) -> None:
        class _FakeDave02:
            def __init__(self) -> None:
                self.ready = True
                self.can_encrypt = False
                self.calls: list[tuple[object, ...]] = []
                self.ignore_commit = False

            def process_commit(self, data: bytes) -> bool:
                self.calls.append(('process_commit', data))
                return not self.ignore_commit

            def process_welcome(self, data: bytes) -> None:
                self.calls.append(('process_welcome', data))

            def prepare_transition(self, tid: int, ver: int) -> None:
                self.calls.append(('prepare_transition', tid, ver))
                if tid == 0:
                    self.can_encrypt = True

            def execute_transition(self, tid: int) -> bool:
                self.calls.append(('execute_transition', tid))
                self.can_encrypt = True
                return True

        async def _run() -> None:
            sess = _FakeDave02()
            sent_ready: list[int] = []

            class _FakeState:
                dave_session: object = sess
                dave_protocol_version = 1
                dave_pending_transitions: dict[int, int] = {}
                dave_downgraded = False

                async def _execute_transition(self, tid: int) -> None:
                    return await VoiceConnectionState._execute_transition(self, tid)  # type: ignore[arg-type]

                async def _recover_from_invalid_commit(self, tid: int) -> None:
                    raise AssertionError(f'Unexpected recover for transition {tid}')

            ws = DiscordVoiceWebSocket.__new__(DiscordVoiceWebSocket)
            ws._connection = _FakeState()  # type: ignore[assignment]
            ws._hook = lambda *a, **kw: asyncio.sleep(0)

            async def _send_tr(tid: int) -> None:
                sent_ready.append(tid)

            ws.send_transition_ready = _send_tr  # type: ignore[method-assign]

            self.assertFalse(VoiceConnectionState.can_encrypt.fget(ws._connection))  # type: ignore[arg-type]
            await ws.received_binary_message(struct.pack('>HBH', 1, ws.MLS_ANNOUNCE_COMMIT_TRANSITION, 7) + b'abc')
            self.assertIn(('prepare_transition', 7, 1), sess.calls)
            self.assertEqual(sent_ready, [7])
            self.assertFalse(VoiceConnectionState.can_encrypt.fget(ws._connection))  # type: ignore[arg-type]

            await ws.received_message({'op': ws.DAVE_EXECUTE_TRANSITION, 'd': {'transition_id': 7}})
            self.assertIn(('execute_transition', 7), sess.calls)
            self.assertTrue(VoiceConnectionState.can_encrypt.fget(ws._connection))  # type: ignore[arg-type]

            sent_ready.clear()
            sess.calls.clear()
            sess.ignore_commit = True
            await ws.received_binary_message(struct.pack('>HBH', 2, ws.MLS_ANNOUNCE_COMMIT_TRANSITION, 9) + b'xyz')
            self.assertEqual(sess.calls, [('process_commit', b'xyz')])
            self.assertEqual(sent_ready, [])

            sess.calls.clear()
            await ws.received_binary_message(struct.pack('>HBH', 3, ws.MLS_WELCOME, 0) + b'w')
            self.assertEqual(sess.calls, [('process_welcome', b'w'), ('prepare_transition', 0, 1)])
            self.assertEqual(sent_ready, [])

            ws._connection.dave_session = types.SimpleNamespace(ready=True)  # type: ignore[assignment]
            self.assertTrue(VoiceConnectionState.can_encrypt.fget(ws._connection))  # type: ignore[arg-type]

        asyncio.run(_run())

    def test_default_live_cushion_cfr_and_audio_async(self) -> None:
        opts = StreamOptions()
        self.assertEqual(opts.live_start_index, -2)

        sender = RtpMediaSender(object(), codec='H264', fps=25)
        streamer = FFmpegMediaStreamer('https://example.com/live/stream.m3u8', sender, opts)
        streamer._apply_probe(MediaProbeInfo(has_video=True, has_audio=True, width=1280, height=720, fps=25.0))
        cmd = streamer._build_video_cmd(is_network=True, audio_tcp_port=45679)
        self.assertEqual(cmd[cmd.index('-live_start_index') + 1], '-2')
        self.assertEqual(cmd[cmd.index('-fps_mode') + 1], 'cfr')
        self.assertEqual(cmd[cmd.index('-af') + 1], 'aresample=async=1:first_pts=0')

        custom_opts = StreamOptions(extra_audio_options=['-af', 'volume=0.8'])
        custom_streamer = FFmpegMediaStreamer('https://example.com/live/stream.m3u8', sender, custom_opts)
        custom_audio = custom_streamer._build_audio_output_args('pipe:1')
        self.assertEqual(custom_audio.count('-af'), 1)
        self.assertEqual(custom_audio[custom_audio.index('-af') + 1], 'volume=0.8')

    def test_shared_clock_rtcp_sender_reports_for_av(self) -> None:
        sent_packets: list[bytes] = []
        key = list(range(32))
        enc = MediaTransportEncryptor(key, 'aead_xchacha20_poly1305_rtpsize')

        class _FakeConn:
            ssrc = 1000
            video_codec = 'H264'
            dave_protocol_version = 0
            dave_session = None
            can_encrypt = False

            def get_video_ssrc(self) -> int:
                return 1001

            def get_transport_encryptor(self) -> MediaTransportEncryptor:
                return enc

            def send_packet(self, pkt: bytes) -> None:
                sent_packets.append(pkt)

        sender = RtpMediaSender(_FakeConn(), codec='H264', fps=25, rtcp_sender_reports=True)
        origin_ntp = 3_900_000_000.25
        sender.start_clock(origin_mono=100.0, origin_ntp=origin_ntp)

        idr = b'\x00\x00\x00\x01\x65\x88\x84\x00\x10'
        sender.send_video_frame(idr, 0.04, rtp_timestamp=90_000, media_time_s=1.0)
        sender.send_audio_packet(b'\xf8\xff\xfe', rtp_timestamp=48_000, media_time_s=1.0)
        # Immediate second packets should be throttled by the 2-second SR interval.
        sender.send_video_frame(idr, 0.04, rtp_timestamp=93_600, media_time_s=1.04)
        sender.send_audio_packet(b'\xf8\xff\xfe', rtp_timestamp=48_960, media_time_s=1.02)

        self.assertEqual(sender.stats['rtcp_video_sr_sent'], 1)
        self.assertEqual(sender.stats['rtcp_audio_sr_sent'], 1)

        box = nacl.secret.Aead(bytes(key))
        sr_entries: dict[int, tuple[float, int]] = {}
        for pkt in sent_packets:
            if len(pkt) >= 8 and pkt[0] == 0x80 and pkt[1] == 200:
                header = pkt[:8]
                _, _, _, ssrc = struct.unpack('>BBHI', header)
                nonce = pkt[-4:] + b'\x00' * 20
                body = box.decrypt(pkt[8:-4], header, nonce)
                ntp_sec, ntp_frac, rtp_ts, _, _ = struct.unpack('>IIIII', body)
                sr_entries[ssrc] = (ntp_sec + ntp_frac / (1 << 32), rtp_ts)

        self.assertEqual(set(sr_entries.keys()), {1000, 1001})
        self.assertAlmostEqual(sr_entries[1001][0], origin_ntp + 1.0, places=5)
        self.assertAlmostEqual(sr_entries[1000][0], origin_ntp + 1.0, places=5)
        self.assertEqual(sr_entries[1001][1], 90_000)
        self.assertEqual(sr_entries[1000][1], 48_000)

    def test_shared_stall_reanchor_avoids_burst(self) -> None:
        sender = RtpMediaSender(object(), codec='H264', fps=25)
        streamer = FFmpegMediaStreamer('https://example.com/live/tv.m3u8', sender)
        origin = streamer._wait_start_barrier(is_video=True)
        # Simulate a 0.6s stall (past _MAX_CATCHUP_S) by moving the shared clock into the past.
        streamer._clock_origin_mono = origin - 0.6
        streamer._epoch_mono = origin - 0.6
        aligned_video = streamer._pace_to_media_time(0.0)
        aligned_audio = streamer._pace_to_media_time(0.0)
        self.assertGreaterEqual(aligned_video, 0.55)
        self.assertAlmostEqual(aligned_video, aligned_audio, delta=0.05)

    def test_audio_target_routes_audio_to_separate_connection(self) -> None:
        self.assertEqual(StreamOptions().audio_target, 'stream')
        self.assertEqual(StreamOptions(audio_target=' MIC ').audio_target, 'mic')
        with self.assertRaises(ValueError):
            StreamOptions(audio_target='speaker')

        video_pkts: list[bytes] = []
        audio_pkts: list[bytes] = []
        v_key = list(range(32))
        a_key = list(range(10, 42))
        v_enc = MediaTransportEncryptor(v_key, 'aead_xchacha20_poly1305_rtpsize')
        a_enc = MediaTransportEncryptor(a_key, 'aead_xchacha20_poly1305_rtpsize')

        class _Conn:
            def __init__(self, ssrc: int, enc: MediaTransportEncryptor, sink: list[bytes]) -> None:
                self.ssrc = ssrc
                self.video_codec = 'H264'
                self.dave_protocol_version = 0
                self.dave_session = None
                self.can_encrypt = False
                self._enc = enc
                self._sink = sink

            def get_video_ssrc(self) -> int:
                return self.ssrc + 1

            def get_transport_encryptor(self) -> MediaTransportEncryptor:
                return self._enc

            def send_packet(self, pkt: bytes) -> None:
                self._sink.append(pkt)

        video_conn = _Conn(2000, v_enc, video_pkts)
        mic_conn = _Conn(3000, a_enc, audio_pkts)
        sender = RtpMediaSender(
            video_conn,
            codec='H264',
            fps=25,
            speaking_flag=2,
            audio_connection=mic_conn,
            audio_speaking_flag=1,
            rtcp_sender_reports=True,
        )
        sender.send_video_frame(b'\x00\x00\x00\x01\x65\x88\x84\x00\x10', 0.04, rtp_timestamp=3600, media_time_s=0.04)
        sender.send_audio_packet(b'\xf8\xff\xfe', rtp_timestamp=1920, media_time_s=0.04)

        self.assertEqual(len(video_pkts), 2)  # 1 RTP video + 1 RTCP video SR
        self.assertEqual(len(audio_pkts), 2)  # 1 RTP audio + 1 RTCP audio SR
        self.assertEqual(struct.unpack('>I', video_pkts[0][8:12])[0], 2001)
        self.assertEqual(struct.unpack('>I', audio_pkts[0][8:12])[0], 3000)
        self.assertEqual(struct.unpack('>I', video_pkts[1][4:8])[0], 2001)
        self.assertEqual(struct.unpack('>I', audio_pkts[1][4:8])[0], 3000)

    def test_stream_client_audio_target_mic_uses_voice_client_speaking(self) -> None:
        async def _run() -> None:
            events: list[tuple[str, object]] = []

            class _FakeConn:
                def __init__(self, ssrc: int) -> None:
                    self.ssrc = ssrc
                    self.video_codec = 'H264'
                    self.dave_protocol_version = 0
                    self.dave_session = None
                    self.can_encrypt = False
                    self.secret_key = list(range(32))
                    self.mode = 'aead_xchacha20_poly1305_rtpsize'
                    self.ws = types.SimpleNamespace(
                        speak=lambda flags: _record(('stream_speak', flags.value)),
                        video_state=lambda **kw: _record(('video_state', kw)),
                    )

                def is_connected(self) -> bool:
                    return True

                def get_video_ssrc(self) -> int:
                    return self.ssrc + 1

                def get_rtx_ssrc(self) -> int:
                    return self.ssrc + 2

                def send_packet(self, pkt: bytes) -> None:
                    pass

            async def _record(item: tuple[str, object]) -> None:
                events.append(item)

            fake_vc = types.SimpleNamespace(
                _connection=_FakeConn(5000),
                sequence=123,
                is_connected=lambda: True,
                is_playing=lambda: False,
                stop=lambda: events.append(('vc_stop', True)),
                update_speaking_state=lambda flags: _record(('mic_speak', flags.value)),
            )

            class _FakeStreamer:
                def __init__(self, source, sender, options, after=None) -> None:
                    self.sender = sender
                    self.effective_width = 1280
                    self.effective_height = 720
                    self.effective_fps = 25.0
                    self._after = after

                def probe(self) -> MediaProbeInfo:
                    return MediaProbeInfo(has_video=True, has_audio=True, width=1280, height=720, fps=25.0)

                def start(self) -> None:
                    events.append(('start', self.sender.audio_connection.ssrc))

                def stop(self) -> None:
                    pass

                def is_running(self) -> bool:
                    return False

            sc = StreamClient.__new__(StreamClient)
            sc.voice_client = fake_vc  # type: ignore[assignment]
            sc.loop = asyncio.get_running_loop()
            sc._preferred_codec = 'H264'
            sc._connection = _FakeConn(7000)  # type: ignore[assignment]
            sc._streamer = None
            sc._sender = None
            sc._preview_task = None
            sc._last_preview_upload_mono = None
            sc._rtcp_listener = None
            sc._video_enabled = False
            sc._audio_target = 'stream'

            import discord.stream_client as sc_mod

            orig_streamer = sc_mod.FFmpegMediaStreamer
            sc_mod.FFmpegMediaStreamer = _FakeStreamer  # type: ignore[assignment]
            try:
                await sc.play(
                    'https://example.com/live.m3u8',
                    options=StreamOptions(audio_target='mic', stream_preview=False),
                )
                self.assertEqual(sc._audio_target, 'mic')
                self.assertEqual(sc._sender.audio_seq, 123)  # type: ignore[union-attr]
                self.assertIn(('start', 5000), events)
                self.assertIn(('mic_speak', 1), events)
                self.assertFalse(any(k == 'stream_speak' for k, _ in events))
                await sc._clear_media_state('mic')
                self.assertIn(('mic_speak', 0), events)
            finally:
                sc_mod.FFmpegMediaStreamer = orig_streamer  # type: ignore[assignment]

        asyncio.run(_run())

    def test_record_h264_keyframe_and_capture_preview_jpeg(self) -> None:
        import subprocess

        gen = subprocess.run(
            [
                'ffmpeg',
                '-hide_banner',
                '-loglevel',
                'error',
                '-f',
                'lavfi',
                '-i',
                'testsrc=size=640x360:rate=25',
                '-frames:v',
                '1',
                '-c:v',
                'libx264',
                '-preset',
                'ultrafast',
                '-profile:v',
                'baseline',
                '-x264-params',
                'aud=1:repeat-headers=1:scenecut=0',
                '-pix_fmt',
                'yuv420p',
                '-f',
                'h264',
                'pipe:1',
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=True,
        )
        sender = RtpMediaSender(object(), codec='H264', fps=25)
        streamer = FFmpegMediaStreamer('https://example.com/live.m3u8', sender, StreamOptions(stream_preview=True))
        streamer._record_h264_keyframe(gen.stdout)
        self.assertTrue(streamer.wait_for_keyframe(timeout=0.5))
        jpeg = streamer.capture_preview_jpeg(max_width=560, quality=6)
        self.assertIsNotNone(jpeg)
        assert jpeg is not None
        self.assertTrue(jpeg.startswith(b'\xff\xd8\xff'))
        self.assertTrue(jpeg.endswith(b'\xff\xd9'))
        self.assertLess(len(jpeg), 200_000)

        with self.assertRaises(ValueError):
            StreamOptions(preview_interval_seconds=0)

    def test_dave_activation_waits_for_keyframe_and_default_gop_is_1s(self) -> None:
        self.assertEqual(StreamOptions().keyframe_interval_seconds, 1.0)
        enc = MediaTransportEncryptor(list(range(32)), 'aead_xchacha20_poly1305_rtpsize')
        sent: list[bytes] = []

        class _FakeDaveSession:
            def encrypt(self, media_type, codec, frame: bytes) -> bytes:
                return frame

        class _FakeConn:
            ssrc = 9000
            video_codec = 'H264'
            dave_protocol_version = 1
            dave_session = _FakeDaveSession()
            can_encrypt = False

            def get_video_ssrc(self) -> int:
                return 9001

            def get_transport_encryptor(self) -> MediaTransportEncryptor:
                return enc

            def send_packet(self, pkt: bytes) -> None:
                sent.append(pkt)

        conn = _FakeConn()
        sender = RtpMediaSender(conn, codec='H264', fps=25, rtcp_sender_reports=False)
        p_frame = b'\x00\x00\x00\x01\x41\x9a\x22\x33'
        idr = b'\x00\x00\x00\x01\x67\x42\x00\x1f\x00\x00\x00\x01\x68\xce\x3c\x80\x00\x00\x00\x01\x65\x88\x84\x00\x10'

        # While DAVE is pending, nothing goes out.
        self.assertEqual(sender.send_video_frame(idr, 0.04), 0)
        # Immediately after DAVE becomes ready, a stray P-frame is dropped until an IDR arrives.
        conn.can_encrypt = True
        self.assertEqual(sender.send_video_frame(p_frame, 0.04), 0)
        self.assertEqual(len(sent), 0)
        self.assertGreater(sender.send_video_frame(idr, 0.04), 0)
        self.assertGreater(len(sent), 0)

    def test_sender_reuse_keeps_clock_monotonic_across_switches(self) -> None:
        sender = RtpMediaSender(object(), codec='H264', fps=25)
        origin = sender.start_clock(origin_mono=100.0, origin_ntp=3_900_000_000.0)
        s1 = FFmpegMediaStreamer('https://example.com/a.m3u8', sender)
        s2 = FFmpegMediaStreamer('https://example.com/b.m3u8', sender)
        self.assertEqual(s1._wait_start_barrier(is_video=True), origin)
        self.assertEqual(s2._wait_start_barrier(is_video=True), origin)
        self.assertGreaterEqual(s2._pace_to_media_time(0.0), s1._pace_to_media_time(0.0))

    def test_stream_client_reuse_preserves_sender_and_updates_preview_after_frame(self) -> None:
        async def _run() -> None:
            events: list[tuple[str, object]] = []
            uploaded: list[bytes] = []

            class _Conn:
                def __init__(self, ssrc: int) -> None:
                    self.ssrc = ssrc
                    self.video_codec = 'H264'
                    self.dave_protocol_version = 0
                    self.dave_session = None
                    self.can_encrypt = True
                    self.ws = types.SimpleNamespace(
                        speak=lambda flags: _rec(('speak', flags.value)),
                        video_state=lambda **kw: _rec(('video_state', kw)),
                    )

                def is_connected(self) -> bool:
                    return True

                def get_video_ssrc(self) -> int:
                    return self.ssrc + 1

                def get_rtx_ssrc(self) -> int:
                    return self.ssrc + 2

            async def _rec(item: tuple[str, object]) -> None:
                events.append(item)

            class _FakeStreamer:
                def __init__(self, source, sender, options, after=None) -> None:
                    self.source = source
                    self.sender = sender
                    self.effective_width = 1280
                    self.effective_height = 720
                    self.effective_fps = 25.0
                    self._after = after
                    self._running = False

                def probe(self) -> MediaProbeInfo:
                    return MediaProbeInfo(has_video=True, has_audio=True, width=1280, height=720, fps=25.0)

                def start(self) -> None:
                    self._running = True
                    events.append(('start', self.source))

                def stop(self) -> None:
                    self._running = False
                    events.append(('stop', self.source))
                    if self._after is not None:
                        self._after(None)

                def is_running(self) -> bool:
                    return self._running

                def wait_for_keyframe(self, timeout: float = 10.0) -> bool:
                    return True

                def capture_preview_jpeg(self) -> bytes:
                    return b'\xff\xd8\xff\xe0ok\xff\xd9'

            async def _upload(img: bytes) -> None:
                uploaded.append(img)

            sc = StreamClient.__new__(StreamClient)
            sc.voice_client = types.SimpleNamespace(is_connected=lambda: True)  # type: ignore[assignment]
            sc.loop = asyncio.get_running_loop()
            sc._preferred_codec = 'H264'
            sc._connection = _Conn(4000)  # type: ignore[assignment]
            sc.stream = types.SimpleNamespace(is_owner=lambda: True, create_preview=_upload)  # type: ignore[assignment]
            sc._streamer = None
            sc._sender = None
            sc._preview_task = None
            sc._last_preview_upload_mono = None
            sc._rtcp_listener = None
            sc._video_enabled = False
            sc._audio_target = 'stream'

            import discord.stream_client as sc_mod

            orig = sc_mod.FFmpegMediaStreamer
            sc_mod.FFmpegMediaStreamer = _FakeStreamer  # type: ignore[assignment]
            try:
                await sc.play('https://example.com/1.m3u8', options=StreamOptions(stream_preview=True))
                first_sender = sc._sender
                assert first_sender is not None
                await asyncio.sleep(0.05)
                # Preview must wait until at least one video frame has actually been sent.
                self.assertEqual(len(uploaded), 0)
                first_sender.stats['video_frames_sent'] = 1
                await asyncio.sleep(0.25)
                self.assertEqual(len(uploaded), 1)

                # Reset cooldown timestamp for this test so the second switch verifies frame gating.
                sc._last_preview_upload_mono = None
                # Switching source reuses the same sender and ignores the old streamer's after-callback.
                await sc.play('https://example.com/2.m3u8', options=StreamOptions(stream_preview=True))
                self.assertIs(sc._sender, first_sender)
                self.assertTrue(first_sender._awaiting_keyframe)
                await asyncio.sleep(0.05)
                self.assertEqual(len(uploaded), 1)
                first_sender.stats['video_frames_sent'] = 2
                await asyncio.sleep(0.25)
                self.assertEqual(len(uploaded), 2)
                self.assertFalse(any(k == 'speak' and v == 0 for k, v in events))
                sc._cancel_preview_task()
            finally:
                sc_mod.FFmpegMediaStreamer = orig  # type: ignore[assignment]

        asyncio.run(_run())

    def test_generate_slate_frames_idle_and_spinner(self) -> None:
        idle = generate_slate_frames('No Live', subtitle='Waiting for source', width=640, height=360, fps=25, spinner=False)
        self.assertGreaterEqual(len(idle), 10)
        self.assertTrue(any((n[0] & 0x1F) == 5 for n in split_annex_b_nalus(idle[0])))
        # Subsequent lookup returns the cached list object.
        idle_cached = generate_slate_frames(
            'No Live', subtitle='Waiting for source', width=640, height=360, fps=25, spinner=False
        )
        self.assertIs(idle, idle_cached)

        loading = generate_slate_frames('Loading...', width=640, height=360, fps=25, spinner=True)
        self.assertGreaterEqual(len(loading), 10)
        self.assertTrue(any((n[0] & 0x1F) == 5 for n in split_annex_b_nalus(loading[0])))

        sender = RtpMediaSender(object(), codec='H264', fps=25)
        slate = LoopingSlateStreamer(idle, sender, width=640, height=360, fps=25)
        self.assertTrue(slate.wait_for_keyframe())
        jpeg = slate.capture_preview_jpeg(max_width=320)
        assert jpeg is not None
        self.assertTrue(jpeg.startswith(b'\xff\xd8\xff'))

    def test_stream_client_play_slate_transitions_without_resetting_sender(self) -> None:
        async def _run() -> None:
            class _Conn:
                ssrc = 6000
                video_codec = 'H264'
                dave_protocol_version = 0
                dave_session = None
                can_encrypt = True
                secret_key = list(range(32))
                mode = 'aead_xchacha20_poly1305_rtpsize'
                ws = types.SimpleNamespace(
                    speak=lambda flags: asyncio.sleep(0),
                    video_state=lambda **kw: asyncio.sleep(0),
                )

                def is_connected(self) -> bool:
                    return True

                def get_video_ssrc(self) -> int:
                    return 6001

                def get_rtx_ssrc(self) -> int:
                    return 6002

                def send_packet(self, pkt: bytes) -> None:
                    pass

            sc = StreamClient.__new__(StreamClient)
            sc.voice_client = types.SimpleNamespace(is_connected=lambda: True)  # type: ignore[assignment]
            sc.loop = asyncio.get_running_loop()
            sc._preferred_codec = 'H264'
            sc._connection = _Conn()  # type: ignore[assignment]
            sc.stream = types.SimpleNamespace(
                is_owner=lambda: True,
                create_preview=lambda img: asyncio.sleep(0),
            )  # type: ignore[assignment]
            sc._streamer = None
            sc._sender = None
            sc._preview_task = None
            sc._last_preview_upload_mono = None
            sc._rtcp_listener = None
            sc._video_enabled = False
            sc._audio_target = 'stream'

            opts = StreamOptions(width=640, height=360, fps=25, stream_preview=True)
            await sc.play_slate('No Live', subtitle='Waiting for source', width=640, height=360, fps=25, options=opts)
            first_sender = sc._sender
            self.assertIsNotNone(first_sender)
            self.assertIsNotNone(sc._preview_task)

            # Transient spinner slate reuses the same sender and skips preview upload by default.
            await sc.play_slate('Loading...', spinner=True, width=640, height=360, fps=25, options=opts)
            self.assertIs(sc._sender, first_sender)
            self.assertIsNone(sc._preview_task)
            sc.stop()

        asyncio.run(_run())

    def test_audio_only_source_uses_minimal_256x144_dark_video(self) -> None:
        opts = StreamOptions(width=1920, height=1080, fps=60, match_source=True, codec='H264')
        sender = RtpMediaSender(object(), codec='H264', fps=60)
        streamer = FFmpegMediaStreamer('http://example.com/radio/playlist.m3u8', sender, opts)
        streamer._apply_probe(MediaProbeInfo(has_video=False, has_audio=True, audio_codec='aac'))

        self.assertEqual(streamer.effective_width, 256)
        self.assertEqual(streamer.effective_height, 144)
        self.assertEqual(streamer.effective_fps, 2.0)
        cmd = streamer._build_video_cmd(is_network=True, audio_tcp_port=45680)
        self.assertIn('color=c=#111318:s=256x144:r=2', cmd)
        self.assertEqual(cmd[cmd.index('-map') + 1], '1:v:0')
        self.assertIn('0:a:0', cmd)
        self.assertIn('tcp://127.0.0.1:45680', cmd)

    def test_audio_visualizer_bars_and_waves_filter_complex(self) -> None:
        with self.assertRaises(ValueError):
            StreamOptions(audio_visualizer='prism')

        sender = RtpMediaSender(object(), codec='H264', fps=15)
        for mode, token in (('bars', 'showfreqs='), ('waves', 'showwaves=')):
            opts = StreamOptions(audio_visualizer=mode, visualizer_width=640, visualizer_height=360, visualizer_fps=15)
            streamer = FFmpegMediaStreamer('http://example.com/radio/playlist.m3u8', sender, opts)
            streamer._apply_probe(MediaProbeInfo(has_video=False, has_audio=True, audio_codec='aac'))
            self.assertEqual(streamer.effective_width, 640)
            self.assertEqual(streamer.effective_height, 360)
            self.assertEqual(streamer.effective_fps, 15.0)
            cmd = streamer._build_video_cmd(is_network=True, audio_tcp_port=45681)
            self.assertIn('-filter_complex', cmd)
            fc = cmd[cmd.index('-filter_complex') + 1]
            self.assertIn('asplit=2[a_vis][a_out]', fc)
            self.assertIn(token, fc)
            self.assertIn('[v]', cmd)
            self.assertIn('[a_out]', cmd)
            self.assertNotIn('-af', cmd)

    def test_aspect_ratio_and_subtitle_filter_chain(self) -> None:
        with self.assertRaises(ValueError):
            StreamOptions(aspect_ratio='invalid')

        opts = StreamOptions(
            width=1280,
            height=720,
            fps=30,
            aspect_ratio='2.40:1',
            subtitle_path='C:\\subs\\movie[1].srt',
        )
        sender = RtpMediaSender(object(), codec='H264', fps=30)
        streamer = FFmpegMediaStreamer('https://example.com/movie.mp4', sender, opts)
        streamer._apply_probe(MediaProbeInfo(has_video=True, has_audio=True, width=1920, height=1080, fps=24.0))
        self.assertEqual(streamer.effective_width, 1280)
        self.assertEqual(streamer.effective_height, 532)

        cmd = streamer._build_video_output_args()
        vf = cmd[cmd.index('-vf') + 1]
        self.assertIn('scale=1280:532:force_original_aspect_ratio=decrease', vf)
        self.assertIn('pad=1280:532:(ow-iw)/2:(oh-ih)/2', vf)
        self.assertIn(r"subtitles='C\:/subs/movie\[1\].srt'", vf)
        self.assertTrue(vf.endswith('format=yuv420p'))

    def test_vbv_bufsize_matches_maxrate_and_start_time_seek(self) -> None:
        opts = StreamOptions(
            width=1280,
            height=720,
            fps=24,
            bitrate_kbps=2000,
            max_bitrate_kbps=3500,
            start_time_seconds=95.5,
        )
        sender = RtpMediaSender(object(), codec='H264', fps=24)
        streamer = FFmpegMediaStreamer('https://example.com/movie.mp4', sender, opts)
        cmd = streamer._build_video_cmd(is_network=True)
        self.assertEqual(cmd[cmd.index('-ss') + 1], '95.50')
        self.assertEqual(cmd[cmd.index('-bufsize') + 1], '875k')

        hls = FFmpegMediaStreamer('https://example.com/live.m3u8', sender, opts)
        hls_cmd = hls._build_common_input_args(is_network=True)
        self.assertNotIn('-ss', hls_cmd)

        # High-FPS streams (>=45fps) use a 2s GOP to halve IDR bursts while 24-30fps stays 1s.
        self.assertEqual(cmd[cmd.index('-g') + 1], '24')
        opts_60 = StreamOptions(width=1920, height=1080, fps=60, keyframe_interval_seconds=1.0)
        s60 = FFmpegMediaStreamer('https://example.com/live.m3u8', sender, opts_60)
        cmd_60 = s60._build_video_cmd(is_network=True)
        self.assertEqual(cmd_60[cmd_60.index('-g') + 1], '120')

    def test_rtcp_nack_triggers_rfc4588_rtx_retransmission(self) -> None:
        key = list(range(32))
        enc = MediaTransportEncryptor(key, 'aead_xchacha20_poly1305_rtpsize')
        sent: list[bytes] = []

        class _Conn:
            ssrc = 1000
            video_codec = 'H264'
            dave_protocol_version = 0
            dave_session = None
            can_encrypt = False

            def get_video_ssrc(self) -> int:
                return 1001

            def get_rtx_ssrc(self) -> int:
                return 1002

            def get_transport_encryptor(self) -> MediaTransportEncryptor:
                return enc

            def send_packet(self, pkt: bytes) -> None:
                sent.append(pkt)

        sender = RtpMediaSender(_Conn(), codec='H264', fps=25, rtcp_sender_reports=False)
        idr = b'\x00\x00\x00\x01\x65' + bytes(range(256)) * 6
        count = sender.send_video_frame(idr, 0.04, rtp_timestamp=3600, media_time_s=0.04)
        self.assertGreaterEqual(count, 2)
        sent.clear()

        # Build an encrypted RTCP Generic NACK (PT=205, FMT=1) requesting seq 1 and seq 2 (PID=1, BLP=0x0001).
        nack_hdr = struct.pack('>BBHI', 0x81, 205, 3, 9999)
        nack_body = struct.pack('>IHH', 1001, 1, 0x0001)
        nack_pkt = enc.encrypt_packet(nack_hdr, nack_body)
        sender.handle_incoming_packet(nack_pkt)

        self.assertEqual(sender.stats['rtcp_packets_seen'], 1)
        self.assertEqual(sender.stats['rtcp_decrypt_errors'], 0)
        self.assertEqual(sender.stats['rtcp_last_pt'], 205)
        self.assertEqual(sender.stats['rtcp_last_fmt'], 1)
        self.assertEqual(sender.stats['rtcp_nack_other_ssrc'], 0)
        self.assertEqual(sender.stats['rtcp_nack_received'], 2)
        self.assertEqual(sender.stats['rtx_packets_sent'], 2)
        self.assertEqual(len(sent), 2)

        # Verify RTX header uses rtx_ssrc=1002, rtx_pt=102, dynamic id=3/id=5 extensions, and 2-byte OSN prefix.
        seen_twcc: list[int] = []
        for expected_osn, wire in zip((1, 2), sent):
            rtx_hdr = wire[:16]
            _, b1, _, ts, ssrc = struct.unpack('>BBHII', rtx_hdr[:12])
            self.assertEqual(rtx_hdr[12:16], b'\xbe\xde\x00\x02')
            self.assertEqual(b1 & 0x7F, 102)
            self.assertEqual(ts, 3600)
            self.assertEqual(ssrc, 1002)
            plaintext = enc.decrypt_packet(rtx_hdr, wire[16:])
            self.assertEqual(plaintext[0], 0x32)
            self.assertEqual(plaintext[4], 0x51)
            seen_twcc.append(struct.unpack_from('>H', plaintext, 5)[0])
            osn = struct.unpack_from('>H', plaintext, 8)[0]
            self.assertEqual(osn, expected_osn)
        self.assertEqual(seen_twcc[1], (seen_twcc[0] + 1) & 0xFFFF)

    def test_twcc_feedback_parser_and_hw_encoder_fallback(self) -> None:
        from discord.video_player import _detect_hardware_h264_encoder, _parse_twcc_feedback

        # Run-length chunk: 4 received (status=1), 2 lost (status=0).
        rl_body = struct.pack('>IHH', 1001, 10, 6) + b'\x00\x00\x00\x01' + struct.pack('>HH', (1 << 13) | 4, 2)
        self.assertEqual(_parse_twcc_feedback(rl_body), (4, 2))

        # 1-bit status vector chunk: 10110 -> 3 received, 2 lost.
        vec = 0x8000 | (0b10110 << 9)
        vec_body = struct.pack('>IHH', 1001, 20, 5) + b'\x00\x00\x00\x02' + struct.pack('>H', vec)
        self.assertEqual(_parse_twcc_feedback(vec_body), (3, 2))

        # Non-existent ffmpeg binary falls back cleanly to None (so caller uses libx264).
        self.assertIsNone(_detect_hardware_h264_encoder('__missing_ffmpeg_binary__'))
        sender = RtpMediaSender(object(), codec='H264', fps=30)
        opts = StreamOptions(hardware_acceleration=True, ffmpeg_executable='__missing_ffmpeg_binary__')
        streamer = FFmpegMediaStreamer('https://example.com/live.m3u8', sender, opts)
        cmd = streamer._build_video_cmd(is_network=True)
        self.assertEqual(cmd[cmd.index('-c:v') + 1], 'libx264')

    def test_fade_in_and_slate_watermark_options(self) -> None:
        from discord.video_player import _build_slate_ffmpeg_cmd

        sender = RtpMediaSender(object(), codec='H264', fps=30)
        opts = StreamOptions(fade_in_seconds=0.6)
        streamer = FFmpegMediaStreamer('https://example.com/live.m3u8', sender, opts)
        v_cmd = streamer._build_video_output_args()
        a_cmd = streamer._build_audio_output_args('pipe:1')
        self.assertIn('fade=t=in:st=0:d=0.60', v_cmd[v_cmd.index('-vf') + 1])
        self.assertIn('afade=t=in:st=0:d=0.60', a_cmd[a_cmd.index('-af') + 1])

        idle_cmd = _build_slate_ffmpeg_cmd(
            ffmpeg_executable='ffmpeg',
            text='No Live',
            subtitle='Waiting for source',
            width=1280,
            height=720,
            fps=60,
            codec='H264',
            spinner=False,
            duration_seconds=2.0,
            with_text=True,
            watermark='Ren Engine 1.1',
        )
        spin_cmd = _build_slate_ffmpeg_cmd(
            ffmpeg_executable='ffmpeg',
            text='Loading...',
            subtitle=None,
            width=1280,
            height=720,
            fps=60,
            codec='H264',
            spinner=True,
            duration_seconds=1.0,
            with_text=True,
            watermark='Ren Engine 1.1',
        )
        self.assertIn('Ren Engine 1.1', idle_cmd[idle_cmd.index('-filter_complex') + 1])
        self.assertIn('Ren Engine 1.1', spin_cmd[spin_cmd.index('-filter_complex') + 1])
        self.assertIn('r=60', ' '.join(idle_cmd))
        self.assertIn('r=60', ' '.join(spin_cmd))

    def test_superfast_main_and_auto_bitrate_scaling(self) -> None:
        defaults = StreamOptions()
        self.assertEqual(defaults.encoder_preset, 'superfast')
        self.assertEqual(defaults.video_profile, 'main')
        self.assertFalse(defaults.auto_bitrate)

        sender = RtpMediaSender(object(), codec='H264', fps=60)
        cases = (
            (854, 480, 30.0, '900k', '1400k', '400k'),
            (1280, 720, 30.0, '1800k', '2600k', '650k'),
            (1920, 1080, 25.0, '2300k', '3200k', '800k'),
            (1920, 1080, 60.0, '3000k', '4000k', '1000k'),
        )
        for w, h, fps, exp_br, exp_max, exp_buf in cases:
            opts = StreamOptions(width=1920, height=1080, fps=60, match_source=True, auto_bitrate=True)
            streamer = FFmpegMediaStreamer('https://example.com/live.m3u8', sender, opts)
            streamer._apply_probe(MediaProbeInfo(has_video=True, has_audio=True, width=w, height=h, fps=fps))
            cmd = streamer._build_video_cmd(is_network=True)
            self.assertEqual(cmd[cmd.index('-preset') + 1], 'superfast')
            self.assertEqual(cmd[cmd.index('-profile:v') + 1], 'main')
            self.assertEqual(cmd[cmd.index('-bf') + 1], '0')
            self.assertEqual(cmd[cmd.index('-b:v') + 1], exp_br)
            self.assertEqual(cmd[cmd.index('-maxrate') + 1], exp_max)
            self.assertEqual(cmd[cmd.index('-bufsize') + 1], exp_buf)

    def test_playlist_seek_opt_in_and_deferred_streamer_activation(self) -> None:
        sender = RtpMediaSender(object(), codec='H264', fps=25)
        opts_seek = StreamOptions(start_time_seconds=42.5, allow_playlist_seek=True)
        hls = FFmpegMediaStreamer('https://example.com/vod/index.m3u8', sender, opts_seek, defer_output=True)
        cmd = hls._build_common_input_args(is_network=True)
        self.assertEqual(cmd[cmd.index('-ss') + 1], '42.50')
        self.assertFalse(hls._activated.is_set())
        self.assertFalse(hls.wait_for_first_frame(timeout=0.05))
        hls.activate()
        self.assertTrue(hls._activated.is_set())

    def test_stream_client_hot_swap_audio_target_keeps_streamer_running(self) -> None:
        async def _run() -> None:
            events: list[tuple[str, int]] = []

            async def _record_speak(target: str, flags: Any) -> None:
                events.append((target, flags.value))

            class _Conn:
                ssrc = 8000
                video_codec = 'H264'
                dave_protocol_version = 0
                dave_session = None
                can_encrypt = True
                secret_key = list(range(32))
                mode = 'aead_xchacha20_poly1305_rtpsize'
                ws = types.SimpleNamespace(
                    speak=lambda flags: _record_speak('stream', flags),
                    video_state=lambda **kw: asyncio.sleep(0),
                )

                def is_connected(self) -> bool:
                    return True

                def get_video_ssrc(self) -> int:
                    return 8001

                def get_rtx_ssrc(self) -> int:
                    return 8002

                def send_packet(self, pkt: bytes) -> None:
                    pass

            mic_conn = types.SimpleNamespace(
                ssrc=9000,
                dave_protocol_version=0,
                dave_session=None,
                can_encrypt=True,
                secret_key=list(range(32)),
                mode='aead_xchacha20_poly1305_rtpsize',
                send_packet=lambda pkt: None,
            )
            vc = types.SimpleNamespace(
                _connection=mic_conn,
                sequence=77,
                is_connected=lambda: True,
                is_playing=lambda: False,
                update_speaking_state=lambda flags: _record_speak('mic', flags),
            )
            sc = StreamClient.__new__(StreamClient)
            sc.voice_client = vc  # type: ignore[assignment]
            sc.loop = asyncio.get_running_loop()
            sc._preferred_codec = 'H264'
            sc._connection = _Conn()  # type: ignore[assignment]
            sc._streamer = types.SimpleNamespace(
                is_running=lambda: True,
                probe_info=MediaProbeInfo(has_video=True, has_audio=True),
                options=StreamOptions(include_audio=True),
            )
            sc._sender = RtpMediaSender(sc._connection, codec='H264', fps=25, speaking_flag=2)
            sc._preview_task = None
            sc._last_preview_upload_mono = None
            sc._rtcp_listener = None
            sc._video_enabled = True
            sc._audio_target = 'stream'

            active_streamer = sc._streamer
            await sc.switch_audio_target('mic')
            self.assertIs(sc._streamer, active_streamer)
            self.assertEqual(sc._audio_target, 'mic')
            self.assertIs(sc._sender.audio_connection, mic_conn)
            self.assertEqual(sc._sender.audio_seq, 77)
            self.assertEqual(events, [('stream', 0), ('mic', 1)])

            await sc.switch_audio_target('stream')
            self.assertIs(sc._streamer, active_streamer)
            self.assertIs(sc._sender.audio_connection, sc._connection)
            self.assertEqual(events[-2:], [('mic', 0), ('stream', 2)])

        asyncio.run(_run())


if __name__ == '__main__':
    unittest.main()
