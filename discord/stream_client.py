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
import logging
import struct
import time
from typing import Any, Callable, Dict, Optional, Tuple, TYPE_CHECKING, TypeVar

from .enums import StreamDeleteReason
from .errors import ClientException
from .flags import SpeakingFlags
from .stream import Stream, StreamProtocol
from .utils import MISSING
from .video_player import (
    FFmpegMediaStreamer,
    LoopingSlateStreamer,
    MediaProbeInfo,
    MediaTransportEncryptor,
    RtpMediaSender,
    StreamOptions,
    default_media_codecs,
    generate_slate_frames,
    normalize_video_codec,
)
from .voice_client import VoiceClient, VoiceProtocol
from .voice_media import (
    RTP_AUDIO_LEVEL_SILENCE,
    VoiceCodec,
    VoiceStream,
    VoiceStreamResolution,
    _audio_rtp_extension_payload,
    _rtp_header_with_one_byte_extensions,
)
from .voice_state import ConnectionFlowState, VoiceConnectionState, has_dave

if TYPE_CHECKING:
    from .client import Client
    from .gateway import DiscordVoiceWebSocket
    from .guild import Guild
    from .types import gateway as gw
    from .types.gateway import VoiceStateUpdateEvent as VoiceStateUpdatePayload
    from .types.voice import TransportEncryptionModes, VoiceServerUpdate as VoiceServerUpdatePayload
    from .user import ClientUser
    from . import abc

    VocalChannel = abc.VocalChannel

__all__ = (
    'StreamConnectionState',
    'StreamClient',
    'VideoVoiceClient',
)

_log = logging.getLogger(__name__)
_LAST_PREVIEW_UPLOAD_BY_KEY: Dict[str, float] = {}
ST = TypeVar('ST', bound=StreamProtocol)


class StreamConnectionState(VoiceConnectionState):
    """Voice connection state tailored for Discord Go Live stream RTC connections."""

    def __init__(self, stream_client: StreamClient, stream: Stream) -> None:
        self.stream: Stream = stream
        self._encryptor: Optional[MediaTransportEncryptor] = None
        self._encryptor_key: Optional[Tuple[Tuple[int, ...], str]] = None
        super().__init__(stream_client)  # type: ignore[arg-type]
        if stream.rtc_server_id is not None:
            self.server_id = stream.rtc_server_id
        if stream.rtc_channel_id is not None:
            self.channel_id = stream.rtc_channel_id
        self.session_id = getattr(stream_client.voice_client, 'session_id', None)

    @property
    def dave_group_id(self) -> int:
        # Discord derives the DAVE MLS group ID for Go Live streams from rtc_server_id - 1.
        server_id = self.server_id or self.stream.rtc_server_id
        if server_id is None:
            raise ClientException('Stream rtc_server_id is not set yet')
        return server_id - 1

    def get_video_ssrc(self) -> int:
        stream_desc = self.video_streams.get('100')
        if stream_desc is not None and isinstance(stream_desc.ssrc, int):
            return stream_desc.ssrc
        return self.ssrc + 1

    def get_rtx_ssrc(self) -> int:
        stream_desc = self.video_streams.get('100')
        if stream_desc is not None and isinstance(stream_desc.rtx_ssrc, int):
            return stream_desc.rtx_ssrc
        return self.ssrc + 2

    def get_transport_encryptor(self) -> Optional[MediaTransportEncryptor]:
        if self.secret_key is MISSING or self.mode is MISSING:
            return None
        key_tuple = (tuple(self.secret_key), self.mode)
        if self._encryptor is None or self._encryptor_key != key_tuple:
            self._encryptor = MediaTransportEncryptor(self.secret_key, self.mode)
            self._encryptor_key = key_tuple
        return self._encryptor

    def _reset_socket(self) -> None:
        if self.socket is not MISSING:
            try:
                self.socket.close()
            except OSError:
                pass
        self._create_socket()

    async def stream_server_update(self, data: gw.StreamServerUpdateEvent) -> None:
        self.token = data['token']
        endpoint = data.get('endpoint')
        if self.stream.rtc_server_id is not None:
            self.server_id = self.stream.rtc_server_id
        if self.stream.rtc_channel_id is not None:
            self.channel_id = self.stream.rtc_channel_id
        if self.session_id is None:
            self.session_id = getattr(self.voice_client.voice_client, 'session_id', None)  # type: ignore[attr-defined]

        if not self.token or not endpoint:
            _log.warning('Stream server update missing endpoint or token; waiting for next update.')
            return

        if endpoint.startswith('wss://'):
            endpoint = endpoint[6:]
        self.endpoint = endpoint

        pending_states = (
            ConnectionFlowState.disconnected,
            ConnectionFlowState.set_guild_voice_state,
            ConnectionFlowState.got_voice_state_update,
        )
        if self.state in pending_states:
            self.endpoint_ip = MISSING
            self._reset_socket()
            self.state = ConnectionFlowState.got_both_voice_updates
        elif self.state is ConnectionFlowState.connected:
            _log.debug('Received STREAM_SERVER_UPDATE while connected; reconnecting stream voice socket.')
            await self.ws.close(4014)
            self._reset_socket()
            self.state = ConnectionFlowState.got_both_voice_updates

    async def voice_state_update(self, data: VoiceStateUpdatePayload) -> None:
        # Ignore main voice channel state events on stream connections.
        return

    async def voice_server_update(self, data: VoiceServerUpdatePayload) -> None:
        # Ignore main voice channel server events on stream connections.
        return

    async def _voice_connect(self, *, self_deaf: bool = False, self_mute: bool = False, self_video: bool = False) -> None:
        # Stream creation is initiated via STREAM_CREATE, never op 4 voice state update.
        return

    async def _voice_disconnect(self) -> None:
        _log.info('Terminating Go Live stream connection for key %s.', self.stream.key)
        self.state = ConnectionFlowState.disconnected
        self._expecting_disconnect = True
        self._disconnected.clear()
        try:
            await self.stream._state.ws.stream_delete(str(self.stream.key))
        except Exception:
            _log.debug('Ignoring error sending STREAM_DELETE for %s.', self.stream.key, exc_info=True)

    async def _inner_connect(
        self, reconnect: bool, self_deaf: bool, self_mute: bool, self_video: bool, resume: bool
    ) -> None:
        for i in range(5):
            _log.info('Starting stream voice handshake (attempt %d)...', i + 1)
            if not resume:
                if self.state is ConnectionFlowState.disconnected:
                    self.state = ConnectionFlowState.set_guild_voice_state
                await self._wait_for_state(ConnectionFlowState.got_both_voice_updates)
                if self.socket is MISSING:
                    self._create_socket()
                _log.info('Stream handshake endpoint found: %s (dave_group_id=%s).', self.endpoint, self.dave_group_id)

            try:
                self.ws = await self._connect_websocket(resume)
                await self._handshake_websocket()
                break
            except Exception:
                if reconnect and i < 4:
                    wait = 1 + i * 2.0
                    _log.exception('Failed to connect stream voice socket; retrying in %ss...', wait)
                    await self.soft_disconnect(with_state=ConnectionFlowState.got_both_voice_updates)
                    resume = False
                    await asyncio.sleep(wait)
                    continue
                await self.disconnect()
                raise


class StreamClient(StreamProtocol):
    """Concrete :class:`StreamProtocol` supporting Discord Go Live video and audio streaming.

    Requires ``PyNaCl``, ``davey``, and ``ffmpeg`` / ``ffprobe`` on ``PATH``.
    """

    media_stream_type: str = 'screen'
    supported_modes: Tuple[TransportEncryptionModes, ...] = (
        'aead_xchacha20_poly1305_rtpsize',
        'xsalsa20_poly1305_lite',
        'xsalsa20_poly1305_suffix',
        'xsalsa20_poly1305',
    )

    def __init__(self, voice_client: VoiceProtocol, stream: Stream, *, preferred_codec: str = 'H264') -> None:
        if not has_dave:
            raise RuntimeError('davey library needed in order to stream video')
        super().__init__(voice_client, stream)
        self.loop: asyncio.AbstractEventLoop = voice_client.client._connection.loop
        self._state = voice_client.client._connection
        self._preferred_codec: str = normalize_video_codec(preferred_codec)
        self._connection: StreamConnectionState = StreamConnectionState(self, stream)
        self._streamer: Optional[Any] = None
        self._sender: Optional[RtpMediaSender] = None
        self._preview_task: Optional[asyncio.Task[None]] = None
        self._last_preview_upload_mono: Optional[float] = None
        self._rtcp_listener: Optional[Callable[[bytes], None]] = None
        self._video_enabled: bool = False
        self._audio_target: str = 'stream'

    @property
    def channel(self) -> Any:
        return self.voice_client.channel

    @property
    def guild(self) -> Optional[Guild]:
        return getattr(self.voice_client, 'guild', None)

    @property
    def user(self) -> ClientUser:
        return self._state.user  # type: ignore[return-value]

    @property
    def ws(self) -> DiscordVoiceWebSocket:
        return self._connection.ws

    @property
    def ssrc(self) -> int:
        return self._connection.ssrc

    @property
    def video_ssrc(self) -> int:
        return self._connection.get_video_ssrc()

    @property
    def rtx_ssrc(self) -> int:
        return self._connection.get_rtx_ssrc()

    @property
    def dave_ready(self) -> bool:
        return self._connection.can_encrypt

    @property
    def stream_stats(self) -> Dict[str, Any]:
        sender = self._sender
        return {
            'connected': self.is_connected(),
            'playing': self.is_playing(),
            'paused': self.is_paused(),
            'video_codec': self._connection.video_codec,
            'audio_codec': self._connection.audio_codec,
            'dave_protocol_version': self._connection.dave_protocol_version,
            'dave_ready': self._connection.can_encrypt,
            'dave_group_id': self._connection.server_id - 1 if self._connection.server_id else None,
            'mode': None if self._connection.mode is MISSING else self._connection.mode,
            'ssrc': None if self._connection.ssrc is MISSING else self._connection.ssrc,
            'video_ssrc': None if self._connection.ssrc is MISSING else self.video_ssrc,
            'audio_target': self._audio_target,
            **(sender.stats if sender is not None else {}),
        }

    def supports_video(self) -> bool:
        return True

    @property
    def codecs(self) -> Tuple[VoiceCodec, ...]:
        return default_media_codecs(self._preferred_codec, include_fallbacks=False)

    @property
    def video_streams(self) -> Tuple[VoiceStream, ...]:
        return (VoiceStream.screen(rid='100', quality=100),)

    def is_connected(self) -> bool:
        return self._connection.is_connected()

    def is_playing(self) -> bool:
        return self._streamer is not None and self._streamer.is_running()

    def is_paused(self) -> bool:
        return self._streamer is not None and self._streamer.is_paused()

    async def on_stream_create(self, stream: Stream, /) -> None:
        self.stream = stream
        if stream.rtc_server_id is not None:
            self._connection.server_id = stream.rtc_server_id
        if stream.rtc_channel_id is not None:
            self._connection.channel_id = stream.rtc_channel_id

    async def on_stream_server_update(self, data: gw.StreamServerUpdateEvent, /) -> None:
        await self._connection.stream_server_update(data)

    async def on_stream_delete(self, stream: Stream, reason: StreamDeleteReason, /) -> None:
        _log.info('Stream %s deleted by server (reason=%s).', stream.key, reason)
        self._detach_rtcp_listener()
        await self.loop.run_in_executor(None, self.stop)
        if self._connection.state is not ConnectionFlowState.disconnected:
            await self._connection.soft_disconnect(with_state=ConnectionFlowState.disconnected)
        self.cleanup()

    async def connect(self, *, timeout: float, reconnect: bool) -> None:
        await self._connection.connect(
            reconnect=reconnect,
            timeout=timeout,
            self_deaf=False,
            self_mute=False,
            self_video=True,
            resume=False,
        )

    async def disconnect(self, *, force: bool = False) -> None:
        self._detach_rtcp_listener()
        await self.loop.run_in_executor(None, self.stop)
        await self._connection.disconnect(force=force, cleanup=True, wait=False)
        self.cleanup()

    async def set_speaking(self, speaking: bool, *, soundshare: bool = True) -> None:
        flags = SpeakingFlags.none()
        if speaking:
            if soundshare:
                flags.soundshare = True
            else:
                flags.voice = True
        if self._connection.ws is not MISSING and self.is_connected():
            await self._connection.ws.speak(flags)

    async def set_video_attributes(
        self,
        enabled: bool,
        *,
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        max_bitrate_bps: int = 2_500_000,
    ) -> None:
        if self._connection.ws is MISSING or not self.is_connected():
            return
        if not enabled:
            self._video_enabled = False
            await self._connection.ws.video_state(video_ssrc=0, rtx_ssrc=0, streams=[])
            return

        v_ssrc = self.video_ssrc
        r_ssrc = self.rtx_ssrc
        stream_desc = VoiceStream(
            'screen',
            rid='100',
            quality=100,
            active=True,
            max_bitrate=max_bitrate_bps,
            max_framerate=fps,
            max_resolution=VoiceStreamResolution.fixed(width=width, height=height),
            ssrc=v_ssrc,
            rtx_ssrc=r_ssrc,
        )
        self._video_enabled = True
        await self._connection.ws.video_state(video_ssrc=v_ssrc, rtx_ssrc=r_ssrc, streams=[stream_desc])

    def _attach_rtcp_listener(self, sender: RtpMediaSender) -> None:
        listener = sender.handle_incoming_packet
        if self._rtcp_listener == listener:
            return
        self._detach_rtcp_listener()
        adder = getattr(self._connection, 'add_socket_listener', None)
        if adder is not None:
            try:
                adder(listener)
                self._rtcp_listener = listener
            except Exception as exc:
                _log.debug('Failed to register RTCP feedback listener: %s', exc)

    def _detach_rtcp_listener(self) -> None:
        listener = self._rtcp_listener
        self._rtcp_listener = None
        if listener is None:
            return
        remover = getattr(self._connection, 'remove_socket_listener', None)
        if remover is not None:
            try:
                remover(listener)
            except Exception:
                pass

    def _prepare_sender(
        self,
        opts: StreamOptions,
        audio_connection: Any,
        audio_speaking_flag: int,
    ) -> RtpMediaSender:
        sender = self._sender
        audio_target = opts.audio_target
        if sender is None:
            sender = RtpMediaSender(
                self._connection,
                codec=opts.codec,
                fps=opts.fps,
                mtu=opts.mtu,
                speaking_flag=SpeakingFlags(soundshare=True).value,
                rtcp_sender_reports=opts.rtcp_sender_reports,
                audio_connection=audio_connection,
                audio_speaking_flag=audio_speaking_flag,
            )
            if audio_target == 'mic':
                sender.audio_seq = getattr(self.voice_client, 'sequence', 0)
            self._sender = sender
        else:
            sender.codec = opts.codec
            sender.mtu = opts.mtu
            sender.rtcp_sender_reports = opts.rtcp_sender_reports
            audio_seq = getattr(self.voice_client, 'sequence', 0) if audio_target == 'mic' else None
            sender.set_audio_route(audio_connection, audio_speaking_flag, audio_seq=audio_seq)
            # Require a fresh keyframe on the new source before forwarding frames.
            sender._awaiting_keyframe = True
        self._audio_target = audio_target
        self._attach_rtcp_listener(sender)
        return sender

    async def switch_audio_target(self, audio_target: str) -> str:
        """Hot-swap outgoing audio between ``stream`` and ``mic`` without restarting FFmpeg."""
        from .video_player import normalize_audio_target

        target = normalize_audio_target(audio_target)
        old_target = self._audio_target
        if old_target == target:
            return target
        audio_connection, audio_speaking_flag = self._resolve_audio_route(target)
        sender = self._sender
        if sender is not None:
            audio_seq = getattr(self.voice_client, 'sequence', 0) if target == 'mic' else None
            sender.set_audio_route(audio_connection, audio_speaking_flag, audio_seq=audio_seq)
        self._audio_target = target
        try:
            await self._set_audio_speaking(False, old_target)
        except Exception:
            pass
        if self._streamer is not None and self._streamer.is_running():
            probe = getattr(self._streamer, 'probe_info', None)
            opts = getattr(self._streamer, 'options', None)
            include_audio = True if opts is None else opts.include_audio
            has_audio = (
                include_audio
                if probe is None
                else ((probe.has_audio or bool(opts and opts.audio_source)) and include_audio)
            )
            await self._set_audio_speaking(has_audio, target)
        return target

    def _resolve_audio_route(self, audio_target: str) -> Tuple[Any, int]:
        if audio_target == 'mic':
            vc = self.voice_client
            if not vc.is_connected() or not hasattr(vc, '_connection'):
                raise ClientException('Voice client is not connected; cannot route audio to mic.')
            if hasattr(vc, 'is_playing') and vc.is_playing():
                vc.stop()
            return vc._connection, SpeakingFlags(voice=True).value  # type: ignore[attr-defined]
        return self._connection, SpeakingFlags(soundshare=True).value

    async def play_slate(
        self,
        text: str = 'No Live',
        *,
        subtitle: Optional[str] = None,
        spinner: bool = False,
        width: int = 1280,
        height: int = 720,
        fps: int = 25,
        watermark: Optional[str] = None,
        options: Optional[StreamOptions] = None,
        upload_preview: Optional[bool] = None,
    ) -> MediaProbeInfo:
        """Display a looping idle or loading slate without dropping the Go Live session."""
        if not self.is_connected():
            raise ClientException('Stream client is not connected.')

        opts = options or StreamOptions(codec=self._preferred_codec, width=width, height=height, fps=fps)
        self._preferred_codec = opts.codec
        old_target = self._audio_target
        audio_target = opts.audio_target
        audio_connection, audio_speaking_flag = self._resolve_audio_route(audio_target)

        await self._stop_active_streamer_async()
        if not self.is_connected():
            raise ClientException('Stream client is not connected.')
        if self._sender is not None and old_target != audio_target:
            try:
                await self._set_audio_speaking(False, old_target)
            except Exception:
                pass

        if self._connection.video_codec and self._connection.video_codec.upper() != opts.codec:
            await self._connection.ws.session_update(self.codecs)

        sender = self._prepare_sender(opts, audio_connection, audio_speaking_flag)
        frames = await self.loop.run_in_executor(
            None,
            lambda: generate_slate_frames(
                text,
                subtitle=subtitle,
                width=width,
                height=height,
                fps=fps,
                codec=opts.codec,
                spinner=spinner,
                watermark=watermark,
                ffmpeg_executable=opts.ffmpeg_executable,
            ),
        )
        streamer = LoopingSlateStreamer(
            frames,
            sender,
            width=width,
            height=height,
            fps=fps,
            codec=opts.codec,
            include_audio=opts.include_audio,
            ffmpeg_executable=opts.ffmpeg_executable,
        )
        self._streamer = streamer
        sender.fps = max(1, int(round(streamer.effective_fps)))
        baseline_frames = sender.stats['video_frames_sent']
        await self.set_video_attributes(
            True,
            width=streamer.effective_width,
            height=streamer.effective_height,
            fps=max(1, int(round(streamer.effective_fps))),
            max_bitrate_bps=getattr(streamer, 'effective_max_bitrate_kbps', opts.max_bitrate_kbps) * 1000,
        )
        await self._set_audio_speaking(opts.include_audio, audio_target)
        probe = await self.loop.run_in_executor(None, streamer.start)

        should_preview = (not spinner) if upload_preview is None else upload_preview
        if should_preview and opts.stream_preview and opts.codec == 'H264' and self.stream.is_owner():
            self._cancel_preview_task()
            interval_s = max(15.0, float(opts.preview_interval_seconds))
            self._preview_task = self.loop.create_task(
                self._preview_loop(streamer, sender, interval_s, baseline_frames=baseline_frames)
            )
        return probe

    async def play(
        self,
        source: str,
        *,
        options: Optional[StreamOptions] = None,
        after: Optional[Callable[[Optional[Exception]], Any]] = None,
        seamless: bool = False,
    ) -> MediaProbeInfo:
        """Start or seamlessly replace the media source on this Go Live stream."""
        if not self.is_connected():
            raise ClientException('Stream client is not connected.')

        opts = options or StreamOptions(codec=self._preferred_codec)
        self._preferred_codec = opts.codec
        old_target = self._audio_target
        audio_target = opts.audio_target
        audio_connection, audio_speaking_flag = self._resolve_audio_route(audio_target)

        codec_mismatch = bool(self._connection.video_codec and self._connection.video_codec.upper() != opts.codec)
        old_streamer = self._streamer
        can_seamless = (
            seamless
            and old_streamer is not None
            and old_streamer.is_running()
            and self._sender is not None
            and not codec_mismatch
        )

        if can_seamless and self._sender is not None:
            sender = self._sender
            streamer_ref: Optional[FFmpegMediaStreamer] = None

            def _wrapped_after(error: Optional[Exception]) -> None:
                if streamer_ref is not None and self._streamer is not streamer_ref:
                    return
                if self.loop.is_running() and not self.loop.is_closed():
                    asyncio.run_coroutine_threadsafe(self._clear_media_state(audio_target), self.loop)
                if after is not None:
                    after(error)

            streamer = FFmpegMediaStreamer(source, sender, opts, after=_wrapped_after, defer_output=True)
            streamer_ref = streamer
            probe = await self.loop.run_in_executor(None, streamer.probe)
            await self.loop.run_in_executor(None, streamer.start)
            ready = await self.loop.run_in_executor(None, streamer.wait_for_first_frame, 10.0)
            if not ready:
                streamer.stop()
                raise ClientException('Timed out preparing replacement stream; kept current stream running.')

            self._cancel_preview_task()
            self._streamer = streamer
            old_streamer.stop()  # type: ignore[union-attr]
            sender.codec = opts.codec
            sender.mtu = opts.mtu
            sender.rtcp_sender_reports = opts.rtcp_sender_reports
            audio_seq = getattr(self.voice_client, 'sequence', 0) if audio_target == 'mic' else None
            sender.set_audio_route(audio_connection, audio_speaking_flag, audio_seq=audio_seq)
            sender._awaiting_keyframe = True
            sender.fps = max(1, int(round(streamer.effective_fps)))
            self._audio_target = audio_target
            self._attach_rtcp_listener(sender)
            if old_target != audio_target:
                try:
                    await self._set_audio_speaking(False, old_target)
                except Exception:
                    pass
            baseline_frames = sender.stats['video_frames_sent']
            await self.set_video_attributes(
                True,
                width=streamer.effective_width,
                height=streamer.effective_height,
                fps=max(1, int(round(streamer.effective_fps))),
                max_bitrate_bps=getattr(streamer, 'effective_max_bitrate_kbps', opts.max_bitrate_kbps) * 1000,
            )
            has_audio = (probe.has_audio or bool(opts.audio_source)) and opts.include_audio
            await self._set_audio_speaking(has_audio, audio_target)
            streamer.activate()
            if (
                opts.stream_preview
                and opts.codec == 'H264'
                and (probe.has_video or opts.audio_visualizer != 'none')
                and self.stream.is_owner()
            ):
                interval_s = max(15.0, float(opts.preview_interval_seconds))
                self._preview_task = self.loop.create_task(
                    self._preview_loop(streamer, sender, interval_s, baseline_frames=baseline_frames)
                )
            return probe

        # Swap out any active FFmpeg streamer without tearing down the Go Live RTC/DAVE session.
        await self._stop_active_streamer_async()
        if not self.is_connected():
            raise ClientException('Stream client is not connected.')
        if self._sender is not None and old_target != audio_target:
            try:
                await self._set_audio_speaking(False, old_target)
            except Exception:
                pass

        if codec_mismatch:
            await self._connection.ws.session_update(self.codecs)

        sender = self._prepare_sender(opts, audio_connection, audio_speaking_flag)

        streamer_ref = None

        def _wrapped_after(error: Optional[Exception]) -> None:
            if streamer_ref is not None and self._streamer is not streamer_ref:
                return
            if self.loop.is_running() and not self.loop.is_closed():
                asyncio.run_coroutine_threadsafe(self._clear_media_state(audio_target), self.loop)
            if after is not None:
                after(error)

        streamer = FFmpegMediaStreamer(source, sender, opts, after=_wrapped_after)
        streamer_ref = streamer
        self._streamer = streamer
        probe = await self.loop.run_in_executor(None, streamer.probe)
        sender.fps = max(1, int(round(streamer.effective_fps)))
        baseline_frames = sender.stats['video_frames_sent']
        await self.set_video_attributes(
            True,
            width=streamer.effective_width,
            height=streamer.effective_height,
            fps=max(1, int(round(streamer.effective_fps))),
            max_bitrate_bps=getattr(streamer, 'effective_max_bitrate_kbps', opts.max_bitrate_kbps) * 1000,
        )
        has_audio = (probe.has_audio or bool(opts.audio_source)) and opts.include_audio
        await self._set_audio_speaking(has_audio, audio_target)
        await self.loop.run_in_executor(None, streamer.start)
        if (
            opts.stream_preview
            and opts.codec == 'H264'
            and (probe.has_video or opts.audio_visualizer != 'none')
            and self.stream.is_owner()
        ):
            self._cancel_preview_task()
            interval_s = max(15.0, float(opts.preview_interval_seconds))
            self._preview_task = self.loop.create_task(
                self._preview_loop(streamer, sender, interval_s, baseline_frames=baseline_frames)
            )
        return probe

    def _cancel_preview_task(self) -> None:
        task = self._preview_task
        self._preview_task = None
        if task is not None and not task.done():
            task.cancel()

    def _stop_active_streamer(self) -> None:
        self._cancel_preview_task()
        streamer = self._streamer
        self._streamer = None
        if streamer is not None:
            streamer.stop()

    async def _stop_active_streamer_async(self) -> None:
        self._cancel_preview_task()
        streamer = self._streamer
        self._streamer = None
        if streamer is not None:
            await self.loop.run_in_executor(None, streamer.stop)

    async def _preview_loop(
        self,
        streamer: Any,
        sender: RtpMediaSender,
        interval_s: float,
        *,
        baseline_frames: int = 0,
    ) -> None:
        try:
            ready = await self.loop.run_in_executor(None, streamer.wait_for_keyframe, 10.0)
            if not ready:
                return
            # Defer the first preview upload until DAVE is active and live frames are flowing.
            while self._streamer is streamer and streamer.is_running() and self.is_connected():
                if sender.stats['video_frames_sent'] > baseline_frames:
                    break
                await asyncio.sleep(0.15)
            first = True
            while self._streamer is streamer and streamer.is_running() and self.is_connected():
                if not first:
                    await asyncio.sleep(interval_s)
                first = False
                if self._streamer is not streamer or not streamer.is_running() or not self.is_connected():
                    break
                if not self.stream.is_owner():
                    break
                jpeg = await self.loop.run_in_executor(None, streamer.capture_preview_jpeg)
                if not jpeg:
                    await asyncio.sleep(min(5.0, interval_s))
                    continue
                raw_key = getattr(self.stream, 'key', None)
                preview_key = str(raw_key) if raw_key is not None else ''
                last_upload = self._last_preview_upload_mono
                shared_last = _LAST_PREVIEW_UPLOAD_BY_KEY.get(preview_key) if preview_key else None
                if shared_last is not None:
                    last_upload = shared_last if last_upload is None else max(last_upload, shared_last)
                if last_upload is not None:
                    elapsed = time.monotonic() - last_upload
                    if elapsed < 60.0:
                        await asyncio.sleep(60.0 - elapsed)
                        if self._streamer is not streamer or not streamer.is_running() or not self.is_connected():
                            break
                try:
                    await self.stream.create_preview(jpeg)
                    now_mono = time.monotonic()
                    self._last_preview_upload_mono = now_mono
                    if preview_key:
                        _LAST_PREVIEW_UPLOAD_BY_KEY[preview_key] = now_mono
                    _log.debug('Uploaded Go Live stream preview (%d bytes).', len(jpeg))
                except Exception as exc:
                    status = getattr(exc, 'status', None)
                    if status in (403, 404):
                        _log.debug('Stopping stream preview uploads after HTTP %s.', status)
                        break
                    _log.debug('Failed to upload Go Live stream preview: %s', exc)
                    if status == 429:
                        if preview_key:
                            _LAST_PREVIEW_UPLOAD_BY_KEY[preview_key] = time.monotonic()
                        await asyncio.sleep(max(interval_s, 60.0))
        except asyncio.CancelledError:
            return

    async def _set_audio_speaking(self, speaking: bool, audio_target: str) -> None:
        if audio_target == 'mic':
            vc = self.voice_client
            if vc.is_connected() and hasattr(vc, 'update_speaking_state'):
                flags = SpeakingFlags(voice=True) if speaking else SpeakingFlags.none()
                await vc.update_speaking_state(flags)  # type: ignore[attr-defined]
            return
        await self.set_speaking(speaking, soundshare=True)

    async def _clear_media_state(self, audio_target: Optional[str] = None) -> None:
        target = self._audio_target if audio_target is None else audio_target
        if target == 'mic' or self.is_connected():
            try:
                await self._set_audio_speaking(False, target)
            except Exception:
                pass
        if self.is_connected():
            try:
                await self.set_video_attributes(False)
            except Exception:
                pass

    def pause(self) -> None:
        if self._streamer is not None:
            self._streamer.pause()

    def resume(self) -> None:
        if self._streamer is not None:
            self._streamer.resume()

    def stop(self) -> None:
        self._stop_active_streamer()
        if self._video_enabled and self.is_connected() and self.loop.is_running() and not self.loop.is_closed():
            asyncio.run_coroutine_threadsafe(self._clear_media_state(self._audio_target), self.loop)
            self._video_enabled = False


class VideoVoiceClient(VoiceClient):
    """A :class:`VoiceClient` subclass supporting webcam video and Go Live :class:`StreamClient`."""

    media_stream_type: str = 'video'
    supported_modes: Tuple[TransportEncryptionModes, ...] = (
        'aead_xchacha20_poly1305_rtpsize',
        'xsalsa20_poly1305_lite',
        'xsalsa20_poly1305_suffix',
        'xsalsa20_poly1305',
    )

    def __init__(self, client: Client, channel: VocalChannel) -> None:
        super().__init__(client, channel)
        self._preferred_codec: str = 'H264'
        self._video_streamer: Optional[FFmpegMediaStreamer] = None
        self._video_sender: Optional[RtpMediaSender] = None
        self._video_enabled: bool = False
        self._transport_encryptor: Optional[MediaTransportEncryptor] = None
        self._transport_encryptor_key: Optional[Tuple[Tuple[int, ...], str]] = None

        # Attach helpers onto the voice connection state so RtpMediaSender can reuse it.
        self._connection.get_transport_encryptor = self._get_transport_encryptor  # type: ignore[attr-defined]
        self._connection.get_video_ssrc = self._get_video_ssrc  # type: ignore[attr-defined]

    def supports_video(self) -> bool:
        return True

    @property
    def codecs(self) -> Tuple[VoiceCodec, ...]:
        return default_media_codecs(self._preferred_codec, include_fallbacks=False)

    @property
    def video_streams(self) -> Tuple[VoiceStream, ...]:
        return (VoiceStream.video(rid='100', quality=100),)

    def _get_transport_encryptor(self) -> Optional[MediaTransportEncryptor]:
        if self._connection.secret_key is MISSING or self._connection.mode is MISSING:
            return None
        key_tuple = (tuple(self._connection.secret_key), self._connection.mode)
        if self._transport_encryptor is None or self._transport_encryptor_key != key_tuple:
            self._transport_encryptor = MediaTransportEncryptor(self._connection.secret_key, self._connection.mode)
            self._transport_encryptor_key = key_tuple
        return self._transport_encryptor

    def _get_video_ssrc(self) -> int:
        stream_desc = self._connection.video_streams.get('100')
        if stream_desc is not None and isinstance(stream_desc.ssrc, int):
            return stream_desc.ssrc
        return self._connection.ssrc + 1

    def _get_rtx_ssrc(self) -> int:
        stream_desc = self._connection.video_streams.get('100')
        if stream_desc is not None and isinstance(stream_desc.rtx_ssrc, int):
            return stream_desc.rtx_ssrc
        return self._connection.ssrc + 2

    def _get_voice_packet(self, data: bytes, *, audio_level: int = RTP_AUDIO_LEVEL_SILENCE):
        encryptor = self._get_transport_encryptor()
        if encryptor is None:
            return super()._get_voice_packet(data, audio_level=audio_level)

        packet = (
            self._connection.dave_session.encrypt_opus(data)
            if self._connection.dave_session and self._connection.can_encrypt
            else data
        )
        header = bytearray(12)
        header[0] = 0x80
        header[1] = 0x78
        struct.pack_into('>H', header, 2, self.sequence)
        struct.pack_into('>I', header, 4, self.timestamp)
        struct.pack_into('>I', header, 8, self.ssrc)

        extension_payload = _audio_rtp_extension_payload(self._speaking_flags.value, audio_level=audio_level)
        if encryptor.mode == 'aead_xchacha20_poly1305_rtpsize' and extension_payload:
            aad = _rtp_header_with_one_byte_extensions(header, extension_payload)
            plaintext = extension_payload + packet
        else:
            aad = bytes(header)
            plaintext = packet
        return encryptor.encrypt_packet(aad, plaintext)

    def is_playing_video(self) -> bool:
        return self._video_streamer is not None and self._video_streamer.is_running()

    @property
    def video_stats(self) -> Dict[str, Any]:
        sender = self._video_sender
        return {
            'connected': self.is_connected(),
            'playing_video': self.is_playing_video(),
            'video_codec': self._connection.video_codec,
            'dave_ready': self._connection.can_encrypt,
            **(sender.stats if sender is not None else {}),
        }

    async def set_self_video(self, enabled: bool) -> None:
        voice_state = self._connection.self_voice_state or self._connection
        if self.guild:
            await self.guild.change_voice_state(
                channel=self.channel,
                self_deaf=voice_state.self_deaf,
                self_mute=voice_state.self_mute,
                self_video=enabled,
            )
        else:
            await self._state.client.change_voice_state(
                channel=self.channel,
                self_deaf=voice_state.self_deaf,
                self_mute=voice_state.self_mute,
                self_video=enabled,
            )

    async def play_video(
        self,
        source: str,
        *,
        options: Optional[StreamOptions] = None,
        after: Optional[Callable[[Optional[Exception]], Any]] = None,
    ) -> MediaProbeInfo:
        """Broadcast a video URL or file as this account's webcam feed in the voice channel."""
        if not self.is_connected():
            raise ClientException('Not connected to voice.')
        if self.is_playing_video():
            self.stop_video()

        opts = options or StreamOptions(codec=self._preferred_codec)
        self._preferred_codec = opts.codec
        if self._connection.video_codec and self._connection.video_codec.upper() != opts.codec:
            await self.ws.session_update(self.codecs)
        await self.set_self_video(True)

        v_ssrc = self._get_video_ssrc()
        r_ssrc = self._get_rtx_ssrc()
        stream_desc = VoiceStream(
            'video',
            rid='100',
            quality=100,
            active=True,
            max_bitrate=opts.max_bitrate_kbps * 1000,
            max_framerate=opts.fps,
            max_resolution=VoiceStreamResolution.fixed(width=opts.width, height=opts.height),
            ssrc=v_ssrc,
            rtx_ssrc=r_ssrc,
        )
        self._video_enabled = True

        sender = RtpMediaSender(
            self._connection,
            codec=opts.codec,
            fps=opts.fps,
            mtu=opts.mtu,
            speaking_flag=SpeakingFlags(voice=True).value,
            rtcp_sender_reports=opts.rtcp_sender_reports,
        )
        self._video_sender = sender

        def _wrapped_after(error: Optional[Exception]) -> None:
            if self.loop.is_running() and not self.loop.is_closed():
                asyncio.run_coroutine_threadsafe(self._clear_cam_state(), self.loop)
            if after is not None:
                after(error)

        streamer = FFmpegMediaStreamer(source, sender, opts, after=_wrapped_after)
        self._video_streamer = streamer
        probe = await self.loop.run_in_executor(None, streamer.probe)
        sender.fps = max(1, int(round(streamer.effective_fps)))
        stream_desc.max_framerate = max(1, int(round(streamer.effective_fps)))
        stream_desc.max_resolution = VoiceStreamResolution.fixed(
            width=streamer.effective_width,
            height=streamer.effective_height,
        )
        await self.ws.video_state(video_ssrc=v_ssrc, rtx_ssrc=r_ssrc, streams=[stream_desc])
        await self.loop.run_in_executor(None, streamer.start)
        if (probe.has_audio or bool(opts.audio_source)) and opts.include_audio:
            await self.update_speaking_state(SpeakingFlags(voice=True))
        return probe

    async def _clear_cam_state(self) -> None:
        if self.is_connected():
            try:
                await self.update_speaking_state(SpeakingFlags.none())
            except Exception:
                pass
            try:
                await self.ws.video_state(video_ssrc=0, rtx_ssrc=0, streams=[])
            except Exception:
                pass
            try:
                await self.set_self_video(False)
            except Exception:
                pass

    def stop_video(self) -> None:
        streamer = self._video_streamer
        self._video_streamer = None
        if streamer is not None:
            streamer.stop()
        if self._video_enabled and self.is_connected() and self.loop.is_running() and not self.loop.is_closed():
            asyncio.run_coroutine_threadsafe(self._clear_cam_state(), self.loop)
            self._video_enabled = False

    async def create_stream(
        self,
        *,
        timeout: float = 30.0,
        reconnect: bool = True,
        cls: Callable[[VoiceProtocol, Stream], ST] = StreamClient,  # type: ignore[assignment]
    ) -> ST:
        return await super().create_stream(timeout=timeout, reconnect=reconnect, cls=cls)

    async def disconnect(self, *, force: bool = False) -> None:
        await self.loop.run_in_executor(None, self.stop_video)
        for stream_client in tuple(self.stream_clients):
            try:
                await stream_client.disconnect(force=force)
            except Exception:
                pass
        await super().disconnect(force=force)
