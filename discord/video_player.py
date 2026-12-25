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

import ctypes
import json
import logging
import queue
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, TYPE_CHECKING

from . import opus
from .voice_media import (
    RTP_AUDIO_LEVEL_SILENCE,
    VoiceCodec,
    _audio_level_from_pcm,
    _audio_rtp_extension_payload,
    _rtp_header_with_one_byte_extensions,
)

if TYPE_CHECKING:
    from .types.voice import TransportEncryptionModes

try:
    import nacl.secret  # type: ignore
    import nacl.utils  # type: ignore

    has_nacl = True
except ImportError:
    has_nacl = False

try:
    import davey  # type: ignore

    has_dave = True
except ImportError:
    has_dave = False

__all__ = (
    'StreamOptions',
    'MediaProbeInfo',
    'probe_media',
    'default_media_codecs',
    'split_annex_b_nalus',
    'H264AccessUnitReader',
    'packetize_h264_nalus',
    'iter_ivf_frames',
    'packetize_vp8_frame',
    'MediaTransportEncryptor',
    'RtpMediaSender',
    'FFmpegMediaStreamer',
    'generate_slate_frames',
    'LoopingSlateStreamer',
)

_log = logging.getLogger(__name__)

_NTP_EPOCH_OFFSET = 2208988800
_RTP_VIDEO_CLOCK_RATE = 90000
_RTP_AUDIO_CLOCK_RATE = 48000
_DEFAULT_MTU = 1200
_VIDEO_EXTENSION_PREAMBLE = b'\xbe\xde\x00\x02'
# One-byte header extensions: id=3 abs-send-time (3B) + id=5 transport-wide-cc (2B), padded to 8B.
_VIDEO_EXTENSION_PAYLOAD = b'\x32\x00\x00\x00\x51\x00\x00\x00'
_HW_ENCODER_LOCK = threading.Lock()
_HW_ENCODER_CACHE: Dict[str, Optional[str]] = {}
_HW_ENCODER_CANDIDATES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ('h264_nvenc', ('-preset', 'p1', '-tune', 'll', '-rc', 'cbr', '-zerolatency', '1', '-aud', '1')),
    ('h264_qsv', ('-preset', 'veryfast', '-low_power', '0', '-look_ahead', '0')),
    ('h264_amf', ('-usage', 'ultralowlatency', '-quality', 'speed', '-rc', 'cbr')),
)
_NETWORK_PREFIXES = ('http://', 'https://', 'rtsp://', 'rtsps://', 'rtmp://', 'rtmps://', 'udp://', 'tcp://')
_PLAYLIST_URL_RE = re.compile(r'\.(?:m3u8?|mpd)(?:$|[?#])', re.IGNORECASE)
_VIDEO_QUEUE_MAXSIZE = 150
_AUDIO_TCP_RCVBUF = 2 * 1024 * 1024
_RTCP_SR_INTERVAL_S = 2.0
_MAX_CATCHUP_S = 0.06
_AV_START_BARRIER_TIMEOUT_S = 0.50
_RTX_CACHE_MAX_PACKETS = 1024
_QUEUE_EOF = object()
_SLATE_CACHE_LOCK = threading.Lock()
_SLATE_CACHE: Dict[Tuple[Any, ...], List[bytes]] = {}

VIDEO_CODEC_PROFILES: Dict[str, Tuple[int, int]] = {
    'H264': (101, 102),
    'H265': (103, 104),
    'VP8': (105, 106),
    'VP9': (107, 108),
    'AV1': (109, 110),
}

_SUPPORTED_VIDEO_CODECS = ('H264', 'VP8')
_SUPPORTED_AUDIO_TARGETS = ('stream', 'mic')
_SUPPORTED_AUDIO_VISUALIZERS = ('none', 'bars', 'waves')


def normalize_audio_target(target: str) -> str:
    """Normalize an audio output route to ``stream`` or ``mic``."""
    lower = target.strip().lower()
    if lower in _SUPPORTED_AUDIO_TARGETS:
        return lower
    raise ValueError(f'Unsupported audio_target {target!r}; expected one of: {", ".join(_SUPPORTED_AUDIO_TARGETS)}')


def normalize_audio_visualizer(mode: str) -> str:
    """Normalize an audio-only visualizer mode to ``none``, ``bars``, or ``waves``."""
    lower = mode.strip().lower()
    if lower in _SUPPORTED_AUDIO_VISUALIZERS:
        return lower
    raise ValueError(
        f'Unsupported audio_visualizer {mode!r}; expected one of: {", ".join(_SUPPORTED_AUDIO_VISUALIZERS)}'
    )


def _parse_aspect_ratio(raw: str) -> Tuple[float, float]:
    cleaned = raw.strip().replace('/', ':')
    if ':' not in cleaned:
        raise ValueError(f'Invalid aspect_ratio {raw!r}; expected format like "16:9", "4:3", or "2.40:1"')
    num_s, den_s = cleaned.split(':', 1)
    try:
        num = float(num_s)
        den = float(den_s)
    except ValueError as exc:
        raise ValueError(f'Invalid aspect_ratio {raw!r}') from exc
    if num <= 0 or den <= 0:
        raise ValueError(f'aspect_ratio values must be positive: {raw!r}')
    return num, den


def _fit_aspect_ratio(box_w: int, box_h: int, ratio_w: float, ratio_h: float) -> Tuple[int, int]:
    target = ratio_w / ratio_h
    if (box_w / box_h) > target:
        out_h = box_h
        out_w = max(2, int(round(box_h * target)))
    else:
        out_w = box_w
        out_h = max(2, int(round(box_w / target)))
    return max(2, out_w - (out_w % 2)), max(2, out_h - (out_h % 2))


def _escape_filter_path(path: str) -> str:
    return (
        path.replace('\\', '/')
        .replace(':', r'\:')
        .replace("'", r"\'")
        .replace('[', r'\[')
        .replace(']', r'\]')
    )


def normalize_video_codec(codec: str) -> str:
    """Normalize a video codec name to ``H264`` or ``VP8``."""
    upper = codec.strip().upper().replace('.', '')
    if upper in ('H264', 'AVC', 'X264'):
        return 'H264'
    if upper == 'VP8':
        return 'VP8'
    raise ValueError(f'Unsupported video codec {codec!r}; expected one of: {", ".join(_SUPPORTED_VIDEO_CODECS)}')


def default_media_codecs(preferred: str = 'H264', *, include_fallbacks: bool = False) -> Tuple[VoiceCodec, ...]:
    """Return the Opus and video :class:`VoiceCodec` descriptors to advertise."""
    norm = normalize_video_codec(preferred)
    pt, rtx_pt = VIDEO_CODEC_PROFILES[norm]
    codecs: List[VoiceCodec] = [
        VoiceCodec.opus(priority=1000, payload_type=120),
        VoiceCodec.video(norm, priority=1000, payload_type=pt, rtx_payload_type=rtx_pt, encode=True, decode=True),
    ]
    if include_fallbacks:
        priority = 2000
        for name in _SUPPORTED_VIDEO_CODECS:
            if name == norm:
                continue
            f_pt, f_rtx = VIDEO_CODEC_PROFILES[name]
            codecs.append(
                VoiceCodec.video(
                    name,
                    priority=priority,
                    payload_type=f_pt,
                    rtx_payload_type=f_rtx,
                    encode=True,
                    decode=True,
                )
            )
            priority += 1000
    return tuple(codecs)


def _ensure_opus_loaded() -> bool:
    if opus.is_loaded():
        return True
    try:
        if opus._load_default() and opus.is_loaded():
            return True
    except Exception:
        pass
    for name in ('opus', 'libopus.so.0', 'libopus.so', 'libopus-0.dll', 'libopus.0.dylib'):
        try:
            opus.load_opus(name)
            if opus.is_loaded():
                return True
        except OSError:
            continue
    return False


_timer_lock = threading.Lock()
_timer_refcount = 0


def _acquire_high_res_timer() -> None:
    """Request 1ms timer resolution on Windows while media streaming threads run."""
    global _timer_refcount
    if sys.platform != 'win32':
        return
    with _timer_lock:
        if _timer_refcount == 0:
            try:
                ctypes.windll.winmm.timeBeginPeriod(1)  # type: ignore[attr-defined]
            except Exception:
                return
        _timer_refcount += 1


def _release_high_res_timer() -> None:
    global _timer_refcount
    if sys.platform != 'win32':
        return
    with _timer_lock:
        if _timer_refcount <= 0:
            return
        _timer_refcount -= 1
        if _timer_refcount == 0:
            try:
                ctypes.windll.winmm.timeEndPeriod(1)  # type: ignore[attr-defined]
            except Exception:
                pass


def _is_network_source(source: str) -> bool:
    lower = source.lower()
    return lower.startswith(_NETWORK_PREFIXES)


def _build_video_extension_payload(twcc_seq: int) -> bytes:
    """Build RFC 5285 one-byte extensions for Discord video: abs-send-time (id=3) and TWCC (id=5)."""
    abs_ts = int((time.time() % 64.0) * (1 << 18)) & 0xFFFFFF
    return bytes((0x32,)) + abs_ts.to_bytes(3, 'big') + struct.pack('>BHB', 0x51, twcc_seq & 0xFFFF, 0x00)


def _parse_twcc_feedback(body: bytes) -> Tuple[int, int]:
    """Return ``(received_count, lost_count)`` from an RFC draft-holmer TWCC RTCP packet body."""
    if len(body) < 14:
        return 0, 0
    pkt_count = struct.unpack_from('>H', body, 6)[0]
    if pkt_count == 0:
        return 0, 0
    remaining = pkt_count
    received = 0
    lost = 0
    off = 12
    while remaining > 0 and off + 2 <= len(body):
        chunk = struct.unpack_from('>H', body, off)[0]
        off += 2
        if (chunk & 0x8000) == 0:
            # Run-length chunk: 2-bit status, 13-bit count.
            status = (chunk >> 13) & 0x3
            run_len = min(remaining, chunk & 0x1FFF)
            if run_len == 0:
                break
            if status in (1, 2):
                received += run_len
            else:
                lost += run_len
            remaining -= run_len
        elif (chunk & 0x4000) == 0:
            # Status vector chunk: 14 x 1-bit symbols.
            take = min(remaining, 14)
            for idx in range(take):
                sym = (chunk >> (13 - idx)) & 0x1
                if sym:
                    received += 1
                else:
                    lost += 1
            remaining -= take
        else:
            # Status vector chunk: 7 x 2-bit symbols.
            take = min(remaining, 7)
            for idx in range(take):
                sym = (chunk >> (12 - idx * 2)) & 0x3
                if sym in (1, 2):
                    received += 1
                else:
                    lost += 1
            remaining -= take
    return received, lost


def _detect_hardware_h264_encoder(ffmpeg_executable: str = 'ffmpeg') -> Optional[str]:
    """Detect and smoke-test a usable GPU H.264 encoder, returning None if unavailable."""
    with _HW_ENCODER_LOCK:
        if ffmpeg_executable in _HW_ENCODER_CACHE:
            return _HW_ENCODER_CACHE[ffmpeg_executable]

    try:
        listed = subprocess.run(
            [ffmpeg_executable, '-hide_banner', '-encoders'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
        encoder_text = listed.stdout.decode('utf-8', 'replace') if listed.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        encoder_text = ''

    detected: Optional[str] = None
    for name, flags in _HW_ENCODER_CANDIDATES:
        if name not in encoder_text:
            continue
        cmd = [
            ffmpeg_executable,
            '-hide_banner',
            '-loglevel',
            'error',
            '-f',
            'lavfi',
            '-i',
            'color=c=black:s=256x144:r=25',
            '-frames:v',
            '1',
            '-vf',
            'format=yuv420p',
            '-c:v',
            name,
            *flags,
            '-profile:v',
            'main',
            '-bf',
            '0',
            '-f',
            'h264',
            '-',
        ]
        try:
            probe = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8, check=False)
            if probe.returncode == 0:
                detected = name
                break
        except (OSError, subprocess.SubprocessError):
            continue

    with _HW_ENCODER_LOCK:
        _HW_ENCODER_CACHE[ffmpeg_executable] = detected
    return detected


def _hw_encoder_flags(name: str) -> Tuple[str, ...]:
    for cand, flags in _HW_ENCODER_CANDIDATES:
        if cand == name:
            return flags
    return ()


def _recommended_bitrate_kbps(width: int, height: int, fps: float) -> Tuple[int, int]:
    """Return balanced (target_kbps, max_kbps) for the effective output dimensions and FPS."""
    px_per_sec = max(1, width) * max(1, height) * max(1.0, fps)
    if px_per_sec <= 16_000_000:
        return 900, 1400
    if px_per_sec <= 32_000_000:
        return 1800, 2600
    if px_per_sec <= 65_000_000:
        return 2300, 3200
    return 3000, 4000


def _parse_fps(raw: Optional[str]) -> Optional[float]:
    if not raw or raw in ('0/0', 'N/A'):
        return None
    if '/' in raw:
        num_s, den_s = raw.split('/', 1)
        try:
            num = float(num_s)
            den = float(den_s)
            if den > 0 and num > 0:
                return num / den
        except ValueError:
            return None
    try:
        val = float(raw)
        return val if val > 0 else None
    except ValueError:
        return None


@dataclass
class StreamOptions:
    """Configuration for FFmpeg video/audio encoding and RTP streaming."""

    width: int = 1280
    height: int = 720
    fps: int = 30
    bitrate_kbps: int = 1500
    max_bitrate_kbps: int = 2500
    codec: str = 'H264'
    hardware_acceleration: bool = False
    include_audio: bool = True
    audio_bitrate_kbps: int = 128
    copy_video: bool = False
    ffmpeg_executable: str = 'ffmpeg'
    ffprobe_executable: str = 'ffprobe'
    before_options: Optional[Sequence[str]] = None
    extra_video_options: Optional[Sequence[str]] = None
    extra_audio_options: Optional[Sequence[str]] = None
    keyframe_interval_seconds: float = 1.0
    rtcp_sender_reports: bool = True
    mtu: int = _DEFAULT_MTU
    user_agent: Optional[str] = None
    audio_source: Optional[str] = None
    match_source: bool = False
    live_start_index: Optional[int] = -2
    single_process_av: bool = True
    audio_target: str = 'stream'
    stream_preview: bool = True
    preview_interval_seconds: float = 90.0
    audio_visualizer: str = 'none'
    visualizer_width: int = 640
    visualizer_height: int = 360
    visualizer_fps: int = 15
    aspect_ratio: Optional[str] = None
    subtitle_path: Optional[str] = None
    start_time_seconds: Optional[float] = None
    allow_playlist_seek: bool = False
    fade_in_seconds: float = 0.0
    encoder_preset: str = 'superfast'
    video_profile: str = 'main'
    auto_bitrate: bool = False

    def __post_init__(self) -> None:
        self.codec = normalize_video_codec(self.codec)
        self.audio_target = normalize_audio_target(self.audio_target)
        self.audio_visualizer = normalize_audio_visualizer(self.audio_visualizer)
        self.encoder_preset = self.encoder_preset.strip() or 'superfast'
        self.video_profile = self.video_profile.strip().lower() or 'main'
        if self.aspect_ratio is not None:
            _parse_aspect_ratio(self.aspect_ratio)
        if self.start_time_seconds is not None and self.start_time_seconds < 0:
            raise ValueError('start_time_seconds must be non-negative')
        if self.fade_in_seconds < 0 or self.fade_in_seconds > 5.0:
            raise ValueError('fade_in_seconds must be between 0 and 5.0')
        if self.preview_interval_seconds <= 0:
            raise ValueError('preview_interval_seconds must be positive')
        if self.visualizer_width < 160 or self.visualizer_height < 120:
            raise ValueError('visualizer dimensions must be at least 160x120')
        if not 1 <= self.visualizer_fps <= 60:
            raise ValueError('visualizer_fps must be between 1 and 60')
        self.visualizer_width -= self.visualizer_width % 2
        self.visualizer_height -= self.visualizer_height % 2
        if self.width <= 0 or self.height <= 0:
            raise ValueError('width and height must be positive integers')
        if self.fps <= 0:
            raise ValueError('fps must be a positive integer')
        if self.bitrate_kbps <= 0 or self.max_bitrate_kbps <= 0:
            raise ValueError('bitrate_kbps and max_bitrate_kbps must be positive integers')
        if self.max_bitrate_kbps < self.bitrate_kbps:
            self.max_bitrate_kbps = self.bitrate_kbps
        if self.mtu < 500 or self.mtu > 1400:
            raise ValueError('mtu must be between 500 and 1400 bytes')


@dataclass
class MediaProbeInfo:
    """Summary returned by :func:`probe_media`."""

    has_video: bool = False
    has_audio: bool = False
    video_codec: Optional[str] = None
    audio_codec: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    fps: Optional[float] = None
    raw_streams: List[Dict[str, Any]] = field(default_factory=list)


def probe_media(
    source: str,
    *,
    ffprobe_executable: str = 'ffprobe',
    timeout: float = 15.0,
    user_agent: Optional[str] = None,
) -> MediaProbeInfo:
    """Inspect a file path or URL using ``ffprobe``."""
    cmd = [
        ffprobe_executable,
        '-v',
        'error',
        '-show_entries',
        'stream=codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate',
    ]
    if _is_network_source(source):
        cmd.extend(['-rw_timeout', str(int(timeout * 1_000_000))])
        if user_agent:
            cmd.extend(['-user_agent', user_agent])
    cmd.extend(['-of', 'json', source])

    info = MediaProbeInfo()
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        _log.warning('ffprobe failed for %s: %s', source, exc)
        return info

    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode('utf-8', 'replace').strip()
        _log.warning('ffprobe returned %s for %s: %s', proc.returncode, source, err)
        return info

    try:
        parsed = json.loads(proc.stdout.decode('utf-8', 'replace'))
    except json.JSONDecodeError as exc:
        _log.warning('Failed to parse ffprobe output for %s: %s', source, exc)
        return info

    streams = parsed.get('streams') or []
    info.raw_streams = streams
    for stream in streams:
        codec_type = stream.get('codec_type')
        if codec_type == 'video' and not info.has_video:
            info.has_video = True
            info.video_codec = stream.get('codec_name')
            info.width = stream.get('width')
            info.height = stream.get('height')
            avg_fps = _parse_fps(stream.get('avg_frame_rate'))
            raw_fps = _parse_fps(stream.get('r_frame_rate'))
            if avg_fps is not None and 1.0 <= avg_fps <= 120.0:
                info.fps = avg_fps
            elif raw_fps is not None and 1.0 <= raw_fps <= 120.0:
                info.fps = raw_fps
            else:
                info.fps = avg_fps or raw_fps
        elif codec_type == 'audio' and not info.has_audio:
            info.has_audio = True
            info.audio_codec = stream.get('codec_name')

    return info


def _find_next_start_code(buf: bytes, start: int = 0) -> Tuple[int, int]:
    """Return ``(index, start_code_length)`` for the next Annex-B start code, or ``(-1, 0)``."""
    length = len(buf)
    pos = start
    while pos <= length - 3:
        idx = buf.find(b'\x00\x00', pos)
        if idx == -1 or idx > length - 3:
            return -1, 0
        if buf[idx + 2] == 1:
            return idx, 3
        if idx <= length - 4 and buf[idx + 2] == 0 and buf[idx + 3] == 1:
            return idx, 4
        pos = idx + 1
    return -1, 0


def split_annex_b_nalus(data: bytes) -> List[bytes]:
    """Split an Annex-B H.264 bitstream into individual NAL units (without start codes)."""
    nalus: List[bytes] = []
    pos, sc_len = _find_next_start_code(data, 0)
    if pos == -1:
        return [data] if data else []

    while pos != -1:
        nal_start = pos + sc_len
        next_pos, next_sc_len = _find_next_start_code(data, nal_start)
        if next_pos == -1:
            nalu = data[nal_start:]
        else:
            nalu = data[nal_start:next_pos]
        if nalu:
            nalus.append(nalu)
        pos, sc_len = next_pos, next_sc_len

    return nalus


def _h264_nal_type(nalu: bytes) -> int:
    return nalu[0] & 0x1F


def _is_h264_keyframe(frame: bytes) -> bool:
    return any(_h264_nal_type(nalu) == 5 for nalu in split_annex_b_nalus(frame) if nalu)


def _h264_is_first_mb_zero(nalu: bytes) -> bool:
    """Return True if the slice header's Exp-Golomb ``first_mb_in_slice`` is 0."""
    if len(nalu) < 2:
        return False
    return (nalu[1] & 0x80) != 0


def _join_annex_b_nalus(nalus: Sequence[bytes]) -> bytes:
    out = bytearray()
    for nalu in nalus:
        out.extend(b'\x00\x00\x00\x01')
        out.extend(nalu)
    return bytes(out)


class H264AccessUnitReader:
    """Incrementally reads an Annex-B H.264 byte stream and yields frame access units."""

    def __init__(self, stream: BinaryIO, *, read_size: int = 65536) -> None:
        self._stream = stream
        self._read_size = read_size
        self._buffer = bytearray()
        self._current_au: List[bytes] = []
        self._has_vcl = False

    def _consume_nalu(self, nalu: bytes) -> Optional[bytes]:
        if not nalu:
            return None
        nal_type = _h264_nal_type(nalu)
        flushed: Optional[bytes] = None

        if nal_type == 9:
            # Access unit delimiter starts a new frame.
            if self._has_vcl and self._current_au:
                flushed = _join_annex_b_nalus(self._current_au)
                self._current_au = []
                self._has_vcl = False
            return flushed

        if nal_type in (6, 7, 8):
            if self._has_vcl and self._current_au:
                flushed = _join_annex_b_nalus(self._current_au)
                self._current_au = []
                self._has_vcl = False
            self._current_au.append(nalu)
            return flushed

        if nal_type in (1, 5):
            if self._has_vcl and _h264_is_first_mb_zero(nalu):
                flushed = _join_annex_b_nalus(self._current_au)
                self._current_au = []
                self._has_vcl = False
            self._current_au.append(nalu)
            self._has_vcl = True
            return flushed

        self._current_au.append(nalu)
        return None

    def __iter__(self) -> Iterator[bytes]:
        while True:
            chunk = self._stream.read(self._read_size)
            if not chunk:
                break
            self._buffer.extend(chunk)

            pos, sc_len = _find_next_start_code(self._buffer, 0)
            if pos == -1:
                if len(self._buffer) > 4 * 1024 * 1024:
                    self._buffer.clear()
                continue

            if pos > 0:
                del self._buffer[:pos]
                pos = 0

            while True:
                nal_start = pos + sc_len
                next_pos, next_sc_len = _find_next_start_code(self._buffer, nal_start)
                if next_pos == -1:
                    break
                nalu = bytes(self._buffer[nal_start:next_pos])
                pos, sc_len = next_pos, next_sc_len
                frame = self._consume_nalu(nalu)
                if frame is not None:
                    yield frame

            if pos > 0:
                del self._buffer[:pos]

        # Flush remaining buffered bytes at EOF.
        for nalu in split_annex_b_nalus(bytes(self._buffer)):
            frame = self._consume_nalu(nalu)
            if frame is not None:
                yield frame
        self._buffer.clear()
        if self._current_au and self._has_vcl:
            yield _join_annex_b_nalus(self._current_au)
            self._current_au = []
            self._has_vcl = False


def packetize_h264_nalus(nalus: Sequence[bytes], *, mtu: int = _DEFAULT_MTU) -> List[Tuple[bytes, bool]]:
    """Packetize H.264 NAL units into RFC 6184 Single NAL / FU-A payloads."""
    filtered = [n for n in nalus if n and _h264_nal_type(n) != 9]
    packets: List[Tuple[bytes, bool]] = []
    max_fu_payload = mtu - 2

    for idx, nalu in enumerate(filtered):
        is_last_nal = idx == len(filtered) - 1
        if len(nalu) <= mtu:
            packets.append((nalu, is_last_nal))
            continue

        nal_header = nalu[0]
        nal_type = nal_header & 0x1F
        fu_indicator = (nal_header & 0xE0) | 28  # FU-A indicator
        body = nalu[1:]
        offset = 0
        total = len(body)

        while offset < total:
            end = min(offset + max_fu_payload, total)
            is_first = offset == 0
            is_last_frag = end == total
            fu_header = nal_type
            if is_first:
                fu_header |= 0x80
            if is_last_frag:
                fu_header |= 0x40
            payload = bytes((fu_indicator, fu_header)) + body[offset:end]
            packets.append((payload, is_last_nal and is_last_frag))
            offset = end

    return packets


def _read_exact(stream: BinaryIO, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = stream.read(count - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def iter_ivf_frames(stream: BinaryIO) -> Iterator[Tuple[bytes, int]]:
    """Yield ``(frame_bytes, pts)`` tuples from an IVF byte stream (VP8)."""
    header = _read_exact(stream, 32)
    if len(header) < 32 or header[:4] != b'DKIF':
        raise ValueError('Invalid IVF stream header')

    while True:
        frame_header = _read_exact(stream, 12)
        if len(frame_header) < 12:
            break
        frame_size, pts = struct.unpack('<IQ', frame_header)
        if frame_size == 0:
            continue
        frame_data = _read_exact(stream, frame_size)
        if len(frame_data) < frame_size:
            break
        yield frame_data, pts


def packetize_vp8_frame(frame: bytes, picture_id: int, *, mtu: int = _DEFAULT_MTU) -> List[Tuple[bytes, bool]]:
    """Packetize a VP8 frame into RFC 7741 RTP payloads with 15-bit PictureID."""
    if not frame:
        return []
    pic_id = picture_id & 0x7FFF
    max_chunk = mtu - 4
    packets: List[Tuple[bytes, bool]] = []
    offset = 0
    total = len(frame)

    while offset < total:
        end = min(offset + max_chunk, total)
        is_first = offset == 0
        is_last = end == total
        byte0 = 0x90 if is_first else 0x80  # X=1, S=1 on first packet
        descriptor = bytes((byte0, 0x80, 0x80 | ((pic_id >> 8) & 0x7F), pic_id & 0xFF))
        packets.append((descriptor + frame[offset:end], is_last))
        offset = end

    return packets


class MediaTransportEncryptor:
    """Thread-safe RTP/RTCP transport encryptor shared across audio and video on one UDP socket."""

    def __init__(self, secret_key: Sequence[int], mode: TransportEncryptionModes | str) -> None:
        if not has_nacl:
            raise RuntimeError('PyNaCl library needed in order to encrypt media packets')
        self.mode: str = mode
        self._key_bytes = bytes(secret_key)
        self._lock = threading.Lock()
        self._nonce = 0
        self._aead = nacl.secret.Aead(self._key_bytes) if mode == 'aead_xchacha20_poly1305_rtpsize' else None
        self._box = nacl.secret.SecretBox(self._key_bytes) if mode != 'aead_xchacha20_poly1305_rtpsize' else None

    def encrypt_packet(self, header: bytes, payload: bytes) -> bytes:
        with self._lock:
            mode = self.mode
            if mode == 'aead_xchacha20_poly1305_rtpsize':
                nonce = bytearray(24)
                struct.pack_into('>I', nonce, 0, self._nonce)
                self._nonce = (self._nonce + 1) & 0xFFFFFFFF
                assert self._aead is not None
                ct = self._aead.encrypt(payload, header, bytes(nonce)).ciphertext
                return header + ct + bytes(nonce[:4])

            if mode == 'xsalsa20_poly1305_lite':
                nonce = bytearray(24)
                struct.pack_into('>I', nonce, 0, self._nonce)
                self._nonce = (self._nonce + 1) & 0xFFFFFFFF
                assert self._box is not None
                return header + self._box.encrypt(payload, bytes(nonce)).ciphertext + bytes(nonce[:4])

            if mode == 'xsalsa20_poly1305_suffix':
                assert self._box is not None
                nonce = nacl.utils.random(nacl.secret.SecretBox.NONCE_SIZE)
                return header + self._box.encrypt(payload, nonce).ciphertext + nonce

            if mode == 'xsalsa20_poly1305':
                assert self._box is not None
                nonce = bytearray(24)
                nonce[:12] = header[:12]
                return header + self._box.encrypt(payload, bytes(nonce)).ciphertext

            raise ValueError(f'Unsupported transport encryption mode: {mode!r}')

    def decrypt_packet(self, header: bytes, payload: bytes) -> bytes:
        """Decrypt an incoming RTP/RTCP packet body produced with this transport mode."""
        with self._lock:
            mode = self.mode
            if mode == 'aead_xchacha20_poly1305_rtpsize':
                if len(payload) < 20:
                    raise ValueError('Encrypted packet too short')
                nonce = payload[-4:] + b'\x00' * 20
                assert self._aead is not None
                return self._aead.decrypt(payload[:-4], header, nonce)

            if mode == 'xsalsa20_poly1305_lite':
                if len(payload) < 20:
                    raise ValueError('Encrypted packet too short')
                nonce = payload[-4:] + b'\x00' * 20
                assert self._box is not None
                return self._box.decrypt(payload[:-4], nonce)

            if mode == 'xsalsa20_poly1305_suffix':
                if len(payload) < 40:
                    raise ValueError('Encrypted packet too short')
                nonce = payload[-24:]
                assert self._box is not None
                return self._box.decrypt(payload[:-24], nonce)

            if mode == 'xsalsa20_poly1305':
                nonce = header[:12].ljust(24, b'\x00')
                assert self._box is not None
                return self._box.decrypt(payload, nonce)

            raise ValueError(f'Unsupported transport encryption mode: {mode!r}')


class RtpMediaSender:
    """Handles RTP/RTCP framing, DAVE E2EE media encryption, and UDP sending for video and audio."""

    def __init__(
        self,
        connection: Any,
        *,
        codec: str = 'H264',
        fps: int = 30,
        mtu: int = _DEFAULT_MTU,
        speaking_flag: int = 2,
        rtcp_sender_reports: bool = True,
        audio_connection: Optional[Any] = None,
        audio_speaking_flag: Optional[int] = None,
    ) -> None:
        self.connection = connection
        self.audio_connection = connection if audio_connection is None else audio_connection
        self.codec = normalize_video_codec(codec)
        self.fps = max(1, fps)
        self.mtu = mtu
        self.speaking_flag = speaking_flag
        self.audio_speaking_flag = speaking_flag if audio_speaking_flag is None else audio_speaking_flag
        self.rtcp_sender_reports = rtcp_sender_reports
        self._audio_encryptor: Optional[MediaTransportEncryptor] = None
        self._audio_encryptor_key: Optional[Tuple[Tuple[int, ...], str]] = None

        self.video_seq = 0
        self.video_timestamp = 0
        self.vp8_picture_id = 0
        self.twcc_seq = 0
        self.rtx_seq = 0
        self.audio_seq = 0
        self.audio_timestamp = 0
        self._rtx_lock = threading.Lock()
        self._rtx_cache: Dict[int, Tuple[int, bool, bool, bytes]] = {}
        self._rtx_order: deque[int] = deque()

        self._video_packets_total = 0
        self._video_bytes_total = 0
        self._audio_packets_total = 0
        self._audio_bytes_total = 0
        self._sr_interval_s = _RTCP_SR_INTERVAL_S
        self._last_video_sr_mono: Optional[float] = None
        self._last_audio_sr_mono: Optional[float] = None
        self._clock_origin_mono: Optional[float] = None
        self._clock_origin_ntp: Optional[float] = None
        self._dave_ready_logged = False
        self._dave_pending_logged = False
        self._dave_was_pending = False
        self._awaiting_keyframe = False

        self._lock = threading.Lock()
        self.stats: Dict[str, int] = {
            'video_frames_sent': 0,
            'video_packets_sent': 0,
            'video_bytes_sent': 0,
            'audio_frames_sent': 0,
            'audio_packets_sent': 0,
            'rtcp_video_sr_sent': 0,
            'rtcp_audio_sr_sent': 0,
            'rtcp_nack_received': 0,
            'rtcp_pli_received': 0,
            'rtx_packets_sent': 0,
            'rtcp_packets_seen': 0,
            'rtcp_decrypt_errors': 0,
            'rtcp_last_pt': 0,
            'rtcp_last_fmt': 0,
            'rtcp_nack_other_ssrc': 0,
            'twcc_reports_received': 0,
            'twcc_packets_received': 0,
            'twcc_packets_lost': 0,
            'dave_encrypted_video_frames': 0,
            'dave_encrypted_audio_frames': 0,
            'dave_skipped_errors': 0,
            'udp_send_errors': 0,
        }

    def start_clock(self, origin_mono: Optional[float] = None, *, origin_ntp: Optional[float] = None) -> float:
        """Initialize the shared monotonic/NTP clock origin used by A/V RTCP sender reports."""
        with self._lock:
            if self._clock_origin_mono is None:
                self._clock_origin_mono = time.monotonic() if origin_mono is None else origin_mono
                self._clock_origin_ntp = (time.time() + _NTP_EPOCH_OFFSET) if origin_ntp is None else origin_ntp
            return self._clock_origin_mono

    def _ntp_timestamp_for(self, media_time_s: Optional[float]) -> float:
        with self._lock:
            if self._clock_origin_mono is None or self._clock_origin_ntp is None:
                self._clock_origin_mono = time.monotonic()
                self._clock_origin_ntp = time.time() + _NTP_EPOCH_OFFSET
            if media_time_s is not None:
                return self._clock_origin_ntp + media_time_s
            return self._clock_origin_ntp + max(0.0, time.monotonic() - self._clock_origin_mono)

    def _get_encryptor(self) -> Optional[MediaTransportEncryptor]:
        getter = getattr(self.connection, 'get_transport_encryptor', None)
        if getter is not None:
            return getter()
        return None

    def set_audio_route(
        self,
        audio_connection: Any,
        audio_speaking_flag: int,
        *,
        audio_seq: Optional[int] = None,
    ) -> bool:
        """Atomically update the target voice connection and speaking flag for outgoing audio."""
        with self._lock:
            changed = (
                self.audio_connection is not audio_connection
                or self.audio_speaking_flag != audio_speaking_flag
            )
            if not changed:
                return False
            self.audio_connection = audio_connection
            self.audio_speaking_flag = audio_speaking_flag
            self._audio_encryptor = None
            self._audio_encryptor_key = None
            self._last_audio_sr_mono = None
            if audio_seq is not None:
                self.audio_seq = audio_seq
            return True

    def _get_audio_encryptor(self, conn: Optional[Any] = None) -> Optional[MediaTransportEncryptor]:
        with self._lock:
            conn = self.audio_connection if conn is None else conn
            if conn is self.connection:
                return self._get_encryptor()
            getter = getattr(conn, 'get_transport_encryptor', None)
            if getter is not None:
                return getter()
            secret_key = getattr(conn, 'secret_key', None)
            mode = getattr(conn, 'mode', None)
            if not secret_key or not mode or not isinstance(mode, str):
                return None
            try:
                key_tuple = (tuple(secret_key), mode)
            except TypeError:
                return None
            if self._audio_encryptor is None or self._audio_encryptor_key != key_tuple:
                self._audio_encryptor = MediaTransportEncryptor(secret_key, mode)
                self._audio_encryptor_key = key_tuple
            return self._audio_encryptor

    def _video_payload_type(self) -> int:
        active = (getattr(self.connection, 'video_codec', None) or self.codec).upper()
        if active in VIDEO_CODEC_PROFILES:
            return VIDEO_CODEC_PROFILES[active][0]
        return VIDEO_CODEC_PROFILES[self.codec][0]

    def _video_rtx_payload_type(self) -> int:
        active = (getattr(self.connection, 'video_codec', None) or self.codec).upper()
        if active in VIDEO_CODEC_PROFILES:
            return VIDEO_CODEC_PROFILES[active][1]
        return VIDEO_CODEC_PROFILES[self.codec][1]

    def _rtx_ssrc(self) -> int:
        getter = getattr(self.connection, 'get_rtx_ssrc', None)
        if getter is not None:
            return getter()
        return self.connection.ssrc + 2

    def _cache_rtx_packet(self, seq: int, ts: int, is_last: bool, use_ext: bool, payload: bytes) -> None:
        with self._rtx_lock:
            self._rtx_cache[seq] = (ts, is_last, use_ext, payload)
            self._rtx_order.append(seq)
            while len(self._rtx_order) > _RTX_CACHE_MAX_PACKETS:
                old_seq = self._rtx_order.popleft()
                if old_seq != seq:
                    self._rtx_cache.pop(old_seq, None)

    def _retransmit_video_packet(self, encryptor: MediaTransportEncryptor, orig_seq: int) -> bool:
        with self._rtx_lock:
            entry = self._rtx_cache.get(orig_seq)
            if entry is None:
                return False
            orig_ts, is_last, use_ext, rtp_payload = entry
            self.rtx_seq = (self.rtx_seq + 1) & 0xFFFF
            rtx_seq = self.rtx_seq

        rtx_ssrc = self._rtx_ssrc()
        rtx_pt = self._video_rtx_payload_type()
        byte0 = 0x90 if use_ext else 0x80
        byte1 = rtx_pt | (0x80 if is_last else 0x00)
        rtp_header = struct.pack('>BBHII', byte0, byte1, rtx_seq, orig_ts & 0xFFFFFFFF, rtx_ssrc)
        osn_payload = struct.pack('>H', orig_seq & 0xFFFF) + rtp_payload
        if use_ext:
            with self._lock:
                self.twcc_seq = (self.twcc_seq + 1) & 0xFFFF
                twcc_seq = self.twcc_seq
            aad = rtp_header + _VIDEO_EXTENSION_PREAMBLE
            plaintext = _build_video_extension_payload(twcc_seq) + osn_payload
        else:
            aad = rtp_header
            plaintext = osn_payload
        try:
            wire_packet = encryptor.encrypt_packet(aad, plaintext)
        except Exception as exc:
            _log.debug('Failed to encrypt RTX packet for seq %s: %s', orig_seq, exc)
            return False
        if self._send_raw(wire_packet):
            with self._lock:
                self.stats['rtx_packets_sent'] += 1
            return True
        return False

    def _process_rtcp_feedback(self, encryptor: MediaTransportEncryptor, pt: int, fmt: int, body: bytes) -> None:
        if len(body) < 4:
            return
        media_ssrc = struct.unpack_from('>I', body, 0)[0]
        if pt == 206 and fmt in (1, 4):
            if media_ssrc == self._video_ssrc():
                with self._lock:
                    self.stats['rtcp_pli_received'] += 1
            return
        if pt == 205 and fmt == 15:
            rec, lost = _parse_twcc_feedback(body)
            if rec or lost:
                with self._lock:
                    self.stats['twcc_reports_received'] += 1
                    self.stats['twcc_packets_received'] += rec
                    self.stats['twcc_packets_lost'] += lost
            return
        if pt != 205 or fmt != 1:
            return
        if media_ssrc != self._video_ssrc():
            with self._lock:
                self.stats['rtcp_nack_other_ssrc'] += 1
            return
        # Generic NACK (RFC 4585): 4-byte media SSRC followed by (PID, BLP) 4-byte entries.
        missing: List[int] = []
        for off in range(4, len(body) - 3, 4):
            pid, blp = struct.unpack_from('>HH', body, off)
            missing.append(pid)
            for bit in range(16):
                if (blp >> bit) & 1:
                    missing.append((pid + 1 + bit) & 0xFFFF)
        if not missing:
            return
        with self._lock:
            self.stats['rtcp_nack_received'] += len(missing)
        for seq in missing:
            self._retransmit_video_packet(encryptor, seq)

    def handle_incoming_packet(self, data: bytes) -> None:
        """Process incoming SRTCP feedback packets (Generic NACK -> RFC 4588 RTX)."""
        if len(data) < 12 or (data[0] >> 6) != 2:
            return
        pt = data[1]
        if not (200 <= pt <= 207):
            return
        first_fmt = data[0] & 0x1F
        with self._lock:
            self.stats['rtcp_packets_seen'] += 1
            self.stats['rtcp_last_pt'] = pt
            self.stats['rtcp_last_fmt'] = first_fmt
        encryptor = self._get_encryptor()
        if encryptor is None:
            return
        header = data[:8]
        try:
            body = encryptor.decrypt_packet(header, data[8:])
        except Exception:
            with self._lock:
                self.stats['rtcp_decrypt_errors'] += 1
            return

        # Parse the first RTCP sub-packet and any trailing sub-packets inside a compound SRTCP message.
        first_fmt = header[0] & 0x1F
        first_words = struct.unpack_from('>H', header, 2)[0]
        first_body_len = (first_words + 1) * 4 - 8
        if first_body_len < 0 or first_body_len > len(body):
            self._process_rtcp_feedback(encryptor, pt, first_fmt, body)
            return
        self._process_rtcp_feedback(encryptor, pt, first_fmt, body[:first_body_len])
        offset = first_body_len
        while offset + 8 <= len(body):
            if (body[offset] >> 6) != 2:
                break
            sub_fmt = body[offset] & 0x1F
            sub_pt = body[offset + 1]
            sub_words = struct.unpack_from('>H', body, offset + 2)[0]
            sub_total = (sub_words + 1) * 4
            if sub_total < 8 or offset + sub_total > len(body):
                break
            sub_body = body[offset + 8 : offset + sub_total]
            self._process_rtcp_feedback(encryptor, sub_pt, sub_fmt, sub_body)
            offset += sub_total

    def _dave_video_codec(self) -> Any:
        if not has_dave:
            return None
        active = (getattr(self.connection, 'video_codec', None) or self.codec).upper()
        if active == 'VP8':
            return davey.Codec.vp8
        return davey.Codec.h264

    def _video_ssrc(self) -> int:
        getter = getattr(self.connection, 'get_video_ssrc', None)
        if getter is not None:
            return getter()
        return self.connection.ssrc + 1

    def _is_dave_video_ready(self) -> bool:
        state = self.connection
        if state.dave_protocol_version == 0:
            return True
        session = state.dave_session
        if session is None or not state.can_encrypt:
            self._dave_ready_logged = False
            self._dave_was_pending = True
            if not self._dave_pending_logged:
                self._dave_pending_logged = True
                _log.info('Waiting for DAVE E2EE session to become ready before sending video frames.')
            # Skip unencrypted video while DAVE key ratchet is pending.
            return False
        self._dave_pending_logged = False
        if self._dave_was_pending:
            self._dave_was_pending = False
            # Wait for the next IDR/keyframe so Discord can decode immediately after DAVE activates.
            self._awaiting_keyframe = True
        if not self._dave_ready_logged:
            self._dave_ready_logged = True
            _log.info('DAVE E2EE session is ready; sending encrypted %s video frames.', self.codec)
        return True

    def _encrypt_dave_video(self, frame: bytes) -> Optional[bytes]:
        state = self.connection
        if state.dave_protocol_version == 0:
            return frame
        session = state.dave_session
        if session is None or not state.can_encrypt:
            return None
        dave_codec = self._dave_video_codec()
        try:
            encrypted = session.encrypt(davey.MediaType.video, dave_codec, frame)
            with self._lock:
                self.stats['dave_encrypted_video_frames'] += 1
            return encrypted
        except Exception as exc:
            with self._lock:
                self.stats['dave_skipped_errors'] += 1
            _log.debug('Skipping video frame after DAVE encrypt error: %s', exc)
            return None

    def _encrypt_dave_audio(self, opus_frame: bytes) -> Optional[bytes]:
        state = self.audio_connection
        if state.dave_protocol_version == 0:
            return opus_frame
        session = state.dave_session
        if session is None or not state.can_encrypt:
            return None
        try:
            encrypted = session.encrypt_opus(opus_frame)
            with self._lock:
                self.stats['dave_encrypted_audio_frames'] += 1
            return encrypted
        except Exception as exc:
            with self._lock:
                self.stats['dave_skipped_errors'] += 1
            _log.debug('Skipping audio frame after DAVE encrypt error: %s', exc)
            return None

    def _send_raw(self, packet: bytes, *, connection: Optional[Any] = None) -> bool:
        target = self.connection if connection is None else connection
        try:
            target.send_packet(packet)
            return True
        except OSError:
            with self._lock:
                self.stats['udp_send_errors'] += 1
            return False

    def _maybe_send_rtcp_sr(
        self,
        encryptor: MediaTransportEncryptor,
        ssrc: int,
        *,
        is_video: bool,
        rtp_timestamp: int,
        packets_total: int,
        bytes_total: int,
        media_time_s: Optional[float] = None,
    ) -> None:
        if not self.rtcp_sender_reports:
            return
        now_mono = time.monotonic()
        with self._lock:
            last_sr = self._last_video_sr_mono if is_video else self._last_audio_sr_mono
            if last_sr is not None and (now_mono - last_sr) < self._sr_interval_s:
                return
            if is_video:
                self._last_video_sr_mono = now_mono
            else:
                self._last_audio_sr_mono = now_mono

        ntp_now = self._ntp_timestamp_for(media_time_s)
        ntp_sec = int(ntp_now)
        ntp_frac = int((ntp_now - ntp_sec) * (1 << 32)) & 0xFFFFFFFF

        header = struct.pack('>BBHI', 0x80, 200, 6, ssrc)
        body = struct.pack(
            '>IIIII',
            ntp_sec & 0xFFFFFFFF,
            ntp_frac,
            rtp_timestamp & 0xFFFFFFFF,
            packets_total & 0xFFFFFFFF,
            bytes_total & 0xFFFFFFFF,
        )
        try:
            packet = encryptor.encrypt_packet(header, body)
        except Exception as exc:
            _log.debug('Failed to build RTCP sender report: %s', exc)
            return
        target_conn = self.connection if is_video else self.audio_connection
        if self._send_raw(packet, connection=target_conn):
            stat_key = 'rtcp_video_sr_sent' if is_video else 'rtcp_audio_sr_sent'
            with self._lock:
                self.stats[stat_key] += 1

    def send_video_frame(
        self,
        frame: bytes,
        frame_duration_s: float,
        *,
        rtp_timestamp: Optional[int] = None,
        media_time_s: Optional[float] = None,
    ) -> int:
        encryptor = self._get_encryptor()
        if encryptor is None:
            return 0

        if rtp_timestamp is not None:
            frame_ts = rtp_timestamp & 0xFFFFFFFF
        else:
            frame_ts = self.video_timestamp & 0xFFFFFFFF
        next_ts = (frame_ts + int(round(_RTP_VIDEO_CLOCK_RATE * frame_duration_s))) & 0xFFFFFFFF

        if not self._is_dave_video_ready():
            self.video_timestamp = next_ts
            return 0

        active_codec = (getattr(self.connection, 'video_codec', None) or self.codec).upper()
        if self._awaiting_keyframe:
            is_key = (
                (bool(frame) and (frame[0] & 1) == 0)
                if active_codec == 'VP8'
                else _is_h264_keyframe(frame)
            )
            if not is_key:
                self.video_timestamp = next_ts
                return 0
            self._awaiting_keyframe = False

        payload_frame = self._encrypt_dave_video(frame)
        if payload_frame is None:
            self.video_timestamp = next_ts
            return 0

        if active_codec == 'VP8':
            chunks = packetize_vp8_frame(payload_frame, self.vp8_picture_id, mtu=self.mtu)
            self.vp8_picture_id = (self.vp8_picture_id + 1) & 0x7FFF
        else:
            nalus = split_annex_b_nalus(payload_frame)
            chunks = packetize_h264_nalus(nalus, mtu=self.mtu)

        if not chunks:
            return 0

        self.video_timestamp = frame_ts
        ssrc = self._video_ssrc()
        pt = self._video_payload_type()
        use_ext = encryptor.mode == 'aead_xchacha20_poly1305_rtpsize'
        packets_sent = 0
        bytes_sent = 0
        total_chunks = len(chunks)
        # Spread large IDR/frame bursts smoothly across the frame slot while releasing the GIL.
        group_size = 2
        pace_step_s = 0.0
        pace_next = 0.0
        if total_chunks >= 6:
            steps = max(1, (total_chunks + group_size - 1) // group_size - 1)
            spread_s = min(0.028, max(0.003, frame_duration_s * 0.70))
            pace_step_s = spread_s / steps
            pace_next = time.perf_counter()

        for idx, (rtp_payload, is_last) in enumerate(chunks):
            if pace_step_s > 0.0 and idx > 0 and (idx % group_size) == 0:
                pace_next += pace_step_s
                rem = pace_next - time.perf_counter()
                if rem > 0.0015:
                    time.sleep(rem - 0.0005)
                while time.perf_counter() < pace_next:
                    time.sleep(0)
            self.video_seq = (self.video_seq + 1) & 0xFFFF
            byte0 = 0x90 if use_ext else 0x80
            byte1 = pt | (0x80 if is_last else 0x00)
            rtp_header = struct.pack('>BBHII', byte0, byte1, self.video_seq, frame_ts, ssrc)

            if use_ext:
                with self._lock:
                    self.twcc_seq = (self.twcc_seq + 1) & 0xFFFF
                    twcc_seq = self.twcc_seq
                aad = rtp_header + _VIDEO_EXTENSION_PREAMBLE
                plaintext = _build_video_extension_payload(twcc_seq) + rtp_payload
            else:
                aad = rtp_header
                plaintext = rtp_payload

            wire_packet = encryptor.encrypt_packet(aad, plaintext)
            if self._send_raw(wire_packet):
                packets_sent += 1
                bytes_sent += len(wire_packet)
                self._cache_rtx_packet(self.video_seq, frame_ts, is_last, use_ext, rtp_payload)

        self._video_packets_total += packets_sent
        self._video_bytes_total = (self._video_bytes_total + bytes_sent) & 0xFFFFFFFF
        self._maybe_send_rtcp_sr(
            encryptor,
            ssrc,
            is_video=True,
            rtp_timestamp=frame_ts,
            packets_total=self._video_packets_total,
            bytes_total=self._video_bytes_total,
            media_time_s=media_time_s,
        )

        self.video_timestamp = next_ts
        with self._lock:
            self.stats['video_frames_sent'] += 1
            self.stats['video_packets_sent'] += packets_sent
            self.stats['video_bytes_sent'] += bytes_sent
        return packets_sent

    def send_audio_packet(
        self,
        opus_frame: bytes,
        *,
        audio_level: int = RTP_AUDIO_LEVEL_SILENCE,
        rtp_timestamp: Optional[int] = None,
        media_time_s: Optional[float] = None,
    ) -> bool:
        with self._lock:
            audio_conn = self.audio_connection
            audio_speaking_flag = self.audio_speaking_flag
        encryptor = self._get_audio_encryptor(audio_conn)
        if encryptor is None:
            return False

        if rtp_timestamp is not None:
            pkt_ts = rtp_timestamp & 0xFFFFFFFF
        else:
            pkt_ts = self.audio_timestamp & 0xFFFFFFFF
        next_ts = (pkt_ts + opus.Encoder.SAMPLES_PER_FRAME) & 0xFFFFFFFF

        payload = self._encrypt_dave_audio(opus_frame)
        if payload is None:
            self.audio_timestamp = next_ts
            return False

        self.audio_timestamp = pkt_ts
        self.audio_seq = (self.audio_seq + 1) & 0xFFFF
        base_header = struct.pack('>BBHII', 0x80, 0x78, self.audio_seq, pkt_ts, audio_conn.ssrc)
        ext_payload = _audio_rtp_extension_payload(audio_speaking_flag, audio_level=audio_level)
        if encryptor.mode == 'aead_xchacha20_poly1305_rtpsize' and ext_payload:
            aad = _rtp_header_with_one_byte_extensions(base_header, ext_payload)
            plaintext = ext_payload + payload
        else:
            aad = base_header
            plaintext = payload

        wire_packet = encryptor.encrypt_packet(aad, plaintext)
        ok = self._send_raw(wire_packet, connection=audio_conn)
        if ok:
            self._audio_packets_total += 1
            self._audio_bytes_total = (self._audio_bytes_total + len(wire_packet)) & 0xFFFFFFFF
            self._maybe_send_rtcp_sr(
                encryptor,
                audio_conn.ssrc,
                is_video=False,
                rtp_timestamp=pkt_ts,
                packets_total=self._audio_packets_total,
                bytes_total=self._audio_bytes_total,
                media_time_s=media_time_s,
            )
            with self._lock:
                self.stats['audio_frames_sent'] += 1
                self.stats['audio_packets_sent'] += 1
        self.audio_timestamp = next_ts
        return ok


class FFmpegMediaStreamer:
    """Streams video and optional audio from a URL or file via FFmpeg subprocesses."""

    def __init__(
        self,
        source: str,
        sender: RtpMediaSender,
        options: Optional[StreamOptions] = None,
        *,
        after: Optional[Callable[[Optional[Exception]], Any]] = None,
        defer_output: bool = False,
    ) -> None:
        self.source = source
        self.sender = sender
        self.options = options or StreamOptions()
        self.after = after

        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._activated = threading.Event()
        if not defer_output:
            self._activated.set()
        self._first_video_ready = threading.Event()
        self._proc_lock = threading.Lock()
        self._video_proc: Optional[subprocess.Popen[bytes]] = None
        self._audio_proc: Optional[subprocess.Popen[bytes]] = None
        self._audio_listen_sock: Optional[socket.socket] = None
        self._audio_conn: Optional[socket.socket] = None
        self._video_thread: Optional[threading.Thread] = None
        self._video_reader_thread: Optional[threading.Thread] = None
        self._audio_thread: Optional[threading.Thread] = None
        self._video_queue: queue.Queue[Any] = queue.Queue(maxsize=_VIDEO_QUEUE_MAXSIZE)
        self._video_ready = threading.Event()
        self._audio_ready = threading.Event()
        self._keyframe_ready = threading.Event()
        self._keyframe_lock = threading.Lock()
        self._latest_keyframe: Optional[bytes] = None
        self._cached_sps: Optional[bytes] = None
        self._cached_pps: Optional[bytes] = None
        self._expect_audio = False
        self._clock_lock = threading.Lock()
        self._clock_origin_mono: Optional[float] = None
        self._epoch_mono: Optional[float] = None
        self._stderr_tail: deque[str] = deque(maxlen=25)
        self._error: Optional[Exception] = None
        self._finished = False
        self._after_called = False
        self._timer_acquired = False
        self.probe_info: Optional[MediaProbeInfo] = None
        self.effective_width: int = self.options.width
        self.effective_height: int = self.options.height
        self.effective_fps: float = float(self.options.fps)
        self.effective_bitrate_kbps: int = self.options.bitrate_kbps
        self.effective_max_bitrate_kbps: int = self.options.max_bitrate_kbps
        self._preserve_native_fps: bool = False
        self._audio_only_fallback: bool = False

    def is_running(self) -> bool:
        return not self._finished and self._video_thread is not None and self._video_thread.is_alive()

    def is_paused(self) -> bool:
        return not self._pause_event.is_set()

    def pause(self) -> None:
        self._pause_event.clear()

    def resume(self) -> None:
        self._pause_event.set()

    def _effective_bitrates(self) -> Tuple[int, int]:
        opts = self.options
        if opts.auto_bitrate and not self._audio_only_fallback:
            return _recommended_bitrate_kbps(self.effective_width, self.effective_height, self.effective_fps)
        return opts.bitrate_kbps, opts.max_bitrate_kbps

    def _update_effective_bitrates(self) -> None:
        self.effective_bitrate_kbps, self.effective_max_bitrate_kbps = self._effective_bitrates()

    def _apply_probe(self, info: MediaProbeInfo) -> None:
        opts = self.options
        self.probe_info = info
        self._preserve_native_fps = False
        self._audio_only_fallback = False

        if not info.has_video and info.has_audio:
            self._audio_only_fallback = True
            self._preserve_native_fps = True
            if opts.audio_visualizer != 'none':
                self.effective_width = opts.visualizer_width
                self.effective_height = opts.visualizer_height
                self.effective_fps = float(opts.visualizer_fps)
            else:
                # 256x144 @ 2 fps (16x9 macroblocks, no cropping) keeps decoders happy at ~3 kbps.
                self.effective_width = 256
                self.effective_height = 144
                self.effective_fps = 2.0
            return

        if opts.aspect_ratio is not None:
            ar_w, ar_h = _parse_aspect_ratio(opts.aspect_ratio)
            self.effective_width, self.effective_height = _fit_aspect_ratio(opts.width, opts.height, ar_w, ar_h)
            if info.fps and 1.0 <= info.fps <= 120.0 and opts.match_source and info.fps <= opts.fps + 0.05:
                self.effective_fps = info.fps
                self._preserve_native_fps = True
            else:
                self.effective_fps = float(opts.fps)
            return

        if not opts.match_source:
            self.effective_width = opts.width
            self.effective_height = opts.height
            self.effective_fps = float(opts.fps)
            return

        if info.width and info.height and info.width > 0 and info.height > 0:
            if info.width <= opts.width and info.height <= opts.height:
                self.effective_width = info.width - (info.width % 2)
                self.effective_height = info.height - (info.height % 2)
            else:
                ratio = min(opts.width / info.width, opts.height / info.height)
                scaled_w = max(2, int(round(info.width * ratio)))
                scaled_h = max(2, int(round(info.height * ratio)))
                self.effective_width = scaled_w - (scaled_w % 2)
                self.effective_height = scaled_h - (scaled_h % 2)
        else:
            self.effective_width = opts.width
            self.effective_height = opts.height

        if info.fps and 1.0 <= info.fps <= 120.0:
            if info.fps <= opts.fps + 0.05:
                self.effective_fps = info.fps
                self._preserve_native_fps = True
            else:
                self.effective_fps = float(opts.fps)
        else:
            self.effective_fps = float(opts.fps)
        self._update_effective_bitrates()

    def probe(self) -> MediaProbeInfo:
        """Probe the input source once and compute effective resolution and FPS."""
        if self.probe_info is not None:
            return self.probe_info
        info = probe_media(
            self.source,
            ffprobe_executable=self.options.ffprobe_executable,
            user_agent=self.options.user_agent,
        )
        self._apply_probe(info)
        return info

    def _build_common_input_args(self, is_network: bool, *, source: Optional[str] = None) -> List[str]:
        opts = self.options
        input_source = source or self.source
        args: List[str] = [opts.ffmpeg_executable, '-hide_banner', '-loglevel', 'warning']
        is_playlist = bool(_PLAYLIST_URL_RE.search(input_source))
        is_http = input_source.lower().startswith(('http://', 'https://'))
        if is_http:
            args.extend(['-rw_timeout', '15000000'])
        if is_network and not is_playlist:
            # Applying HTTP reconnect flags to HLS/DASH playlists loops on playlist EOF in FFmpeg.
            args.extend(['-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '5'])
            if is_http:
                args.extend(['-reconnect_on_network_error', '1'])
        elif is_http and is_playlist:
            args.extend(['-reconnect_on_network_error', '1', '-reconnect_delay_max', '5'])
        elif not is_network:
            args.append('-re')
        if is_network and is_playlist and opts.live_start_index is not None:
            if re.search(r'\.m3u8?(?:$|[?#])', input_source, re.IGNORECASE):
                args.extend(['-live_start_index', str(opts.live_start_index)])
        if opts.user_agent and is_network:
            args.extend(['-user_agent', opts.user_agent])
        if opts.start_time_seconds and opts.start_time_seconds > 0 and (not is_playlist or opts.allow_playlist_seek):
            args.extend(['-ss', f'{opts.start_time_seconds:.2f}'])
        if opts.before_options:
            args.extend(opts.before_options)
        args.extend(['-i', input_source])
        return args

    def _build_visualizer_filter(self, *, split_audio: bool) -> str:
        opts = self.options
        w = self.effective_width
        h = self.effective_height
        if split_audio:
            prefix = '[0:a:0]aresample=async=1:first_pts=0,asplit=2[a_vis][a_out];'
        else:
            prefix = '[0:a:0]aresample=async=1:first_pts=0[a_vis];'
        if opts.audio_visualizer == 'waves':
            return f'{prefix}[a_vis]showwaves=s={w}x{h}:mode=cline:colors=0x5865F2:scale=sqrt,format=yuv420p[v]'
        inner_w = max(128, w - 48)
        inner_w -= inner_w % 2
        inner_h = max(96, h - 64)
        inner_h -= inner_h % 2
        return (
            f'{prefix}[a_vis]showfreqs=s={inner_w}x{inner_h}:mode=bar:cmode=combined:'
            f'fscale=log:ascale=cbrt:averaging=1:colors=0x5865F2:win_size=512,'
            f'pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,format=yuv420p[v]'
        )

    def _build_video_output_args(self) -> List[str]:
        opts = self.options
        if self._audio_only_fallback:
            use_vis = opts.audio_visualizer != 'none'
            gop = max(1, int(round(self.effective_fps)))
            if use_vis:
                args = ['-map', '[v]', '-an', '-fps_mode', 'cfr', '-r', str(gop)]
                target_br = min(opts.bitrate_kbps, 450)
                max_br = min(opts.max_bitrate_kbps, 750)
                br_args = ['-b:v', f'{target_br}k', '-maxrate', f'{max_br}k', '-bufsize', f'{max_br}k']
            else:
                args = ['-map', '1:v:0', '-an', '-vf', 'format=yuv420p', '-fps_mode', 'cfr']
                br_args = []
            if opts.codec == 'VP8':
                args.extend(
                    [
                        '-c:v',
                        'libvpx',
                        '-deadline',
                        'realtime',
                        '-cpu-used',
                        '8',
                        '-lag-in-frames',
                        '0',
                        *(br_args or ['-b:v', '20k']),
                        '-g',
                        str(gop),
                        '-keyint_min',
                        str(gop),
                        '-f',
                        'ivf',
                        'pipe:1',
                    ]
                )
            else:
                args.extend(
                    [
                        '-c:v',
                        'libx264',
                        '-preset',
                        'ultrafast',
                        '-tune',
                        'zerolatency',
                        '-profile:v',
                        'baseline',
                        '-bf',
                        '0',
                        '-x264-params',
                        'aud=1:repeat-headers=1:scenecut=0',
                        *br_args,
                        '-g',
                        str(gop),
                        '-keyint_min',
                        str(gop),
                        '-f',
                        'h264',
                        'pipe:1',
                    ]
                )
            return args

        args: List[str] = ['-map', '0:v:0', '-an'] if self.probe_info is None or self.probe_info.has_video else ['-an']
        gop_seconds = (
            max(opts.keyframe_interval_seconds, 2.0)
            if self.effective_fps >= 45.0
            else opts.keyframe_interval_seconds
        )
        gop = max(1, int(round(self.effective_fps * gop_seconds)))

        if opts.copy_video and opts.codec == 'H264':
            args.extend(['-c:v', 'copy', '-bsf:v', 'h264_mp4toannexb', '-f', 'h264'])
            if opts.extra_video_options:
                args.extend(opts.extra_video_options)
            args.append('pipe:1')
            return args

        if opts.aspect_ratio is not None:
            out_w = self.effective_width
            out_h = self.effective_height
            vf_parts = [
                f'scale={out_w}:{out_h}:force_original_aspect_ratio=decrease',
                f'pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2',
            ]
        elif opts.match_source:
            src_w = self.probe_info.width if self.probe_info else None
            src_h = self.probe_info.height if self.probe_info else None
            if src_w and src_h and src_w <= opts.width and src_h <= opts.height:
                vf_parts = ['scale=trunc(iw/2)*2:trunc(ih/2)*2']
            else:
                vf_parts = [
                    f'scale={opts.width}:{opts.height}:force_original_aspect_ratio=decrease',
                    'scale=trunc(iw/2)*2:trunc(ih/2)*2',
                ]
        else:
            vf_parts = [
                f'scale={opts.width}:{opts.height}:force_original_aspect_ratio=decrease',
                f'pad={opts.width}:{opts.height}:(ow-iw)/2:(oh-ih)/2',
            ]
        if opts.subtitle_path:
            vf_parts.append(f"subtitles='{_escape_filter_path(opts.subtitle_path)}'")
        if opts.fade_in_seconds > 0:
            vf_parts.append(f'fade=t=in:st=0:d={opts.fade_in_seconds:.2f}')
        vf_parts.append('format=yuv420p')
        vf = ','.join(vf_parts)

        args.extend(['-vf', vf, '-fps_mode', 'cfr'])
        if not self._preserve_native_fps:
            fps_arg = str(int(round(self.effective_fps)))
            args.extend(['-r', fps_arg])

        target_br, max_br = self._effective_bitrates()
        self.effective_bitrate_kbps, self.effective_max_bitrate_kbps = target_br, max_br
        # Use a tight ~250ms WebRTC VBV window so IDR keyframes never create 100+ packet UDP spikes.
        vbv_buf_br = max(400, max_br // 4)
        if opts.codec == 'VP8':
            args.extend(
                [
                    '-c:v',
                    'libvpx',
                    '-deadline',
                    'realtime',
                    '-cpu-used',
                    '8',
                    '-lag-in-frames',
                    '0',
                    '-error-resilient',
                    '1',
                    '-b:v',
                    f'{target_br}k',
                    '-maxrate',
                    f'{max_br}k',
                    '-bufsize',
                    f'{vbv_buf_br}k',
                    '-g',
                    str(gop),
                    '-keyint_min',
                    str(gop),
                    '-f',
                    'ivf',
                ]
            )
        else:
            hw_encoder = (
                _detect_hardware_h264_encoder(opts.ffmpeg_executable)
                if opts.hardware_acceleration
                else None
            )
            encoder = hw_encoder or 'libx264'
            args.extend(['-c:v', encoder])
            if hw_encoder is not None:
                args.extend(_hw_encoder_flags(hw_encoder))
            else:
                args.extend(
                    [
                        '-preset',
                        opts.encoder_preset,
                        '-tune',
                        'zerolatency',
                        '-x264-params',
                        'aud=1:repeat-headers=1:scenecut=0',
                    ]
                )
            args.extend(
                [
                    '-profile:v',
                    opts.video_profile,
                    '-bf',
                    '0',
                    '-b:v',
                    f'{target_br}k',
                    '-maxrate',
                    f'{max_br}k',
                    '-bufsize',
                    f'{vbv_buf_br}k',
                    '-g',
                    str(gop),
                    '-keyint_min',
                    str(gop),
                ]
            )
            if hw_encoder in ('h264_qsv', 'h264_amf'):
                args.extend(['-bsf:v', 'h264_metadata=aud=insert'])
            args.extend(['-f', 'h264'])

        if opts.extra_video_options:
            args.extend(opts.extra_video_options)
        args.append('pipe:1')
        return args

    def _build_audio_output_args(self, target: str) -> List[str]:
        opts = self.options
        extra = list(opts.extra_audio_options) if opts.extra_audio_options else []
        args: List[str] = [
            '-map',
            '0:a:0',
            '-vn',
        ]
        if '-af' not in extra and '-filter:a' not in extra:
            af_chain = 'aresample=async=1:first_pts=0'
            if opts.fade_in_seconds > 0:
                af_chain += f',afade=t=in:st=0:d={opts.fade_in_seconds:.2f}'
            args.extend(['-af', af_chain])
        args.extend(
            [
                '-f',
                's16le',
                '-ar',
                str(_RTP_AUDIO_CLOCK_RATE),
                '-ac',
                '2',
            ]
        )
        if extra:
            args.extend(extra)
        args.append(target)
        return args

    def _build_video_cmd(self, is_network: bool, *, audio_tcp_port: Optional[int] = None) -> List[str]:
        cmd = self._build_common_input_args(is_network)
        use_vis = self._audio_only_fallback and self.options.audio_visualizer != 'none'
        if use_vis:
            split_audio = audio_tcp_port is not None
            cmd.extend(['-filter_complex', self._build_visualizer_filter(split_audio=split_audio)])
            cmd.extend(self._build_video_output_args())
            if audio_tcp_port is not None:
                extra = list(self.options.extra_audio_options) if self.options.extra_audio_options else []
                cmd.extend(
                    [
                        '-map',
                        '[a_out]',
                        '-vn',
                        '-f',
                        's16le',
                        '-ar',
                        str(_RTP_AUDIO_CLOCK_RATE),
                        '-ac',
                        '2',
                        *extra,
                        f'tcp://127.0.0.1:{audio_tcp_port}',
                    ]
                )
            return cmd
        if self._audio_only_fallback:
            cmd.extend(['-f', 'lavfi', '-i', 'color=c=#111318:s=256x144:r=2'])
        cmd.extend(self._build_video_output_args())
        if audio_tcp_port is not None:
            cmd.extend(self._build_audio_output_args(f'tcp://127.0.0.1:{audio_tcp_port}'))
        return cmd

    def _build_audio_cmd(self, is_network: bool, *, source: Optional[str] = None) -> List[str]:
        audio_input = source or self.source
        cmd = self._build_common_input_args(_is_network_source(audio_input) if source else is_network, source=audio_input)
        cmd.extend(self._build_audio_output_args('pipe:1'))
        return cmd

    def start(self) -> MediaProbeInfo:
        if self._video_thread is not None:
            raise RuntimeError('FFmpegMediaStreamer has already been started')

        probe = self.probe()
        is_network = _is_network_source(self.source)
        audio_source = self.options.audio_source
        has_audio_input = bool(audio_source) or probe.has_audio
        opus_ready = self.options.include_audio and has_audio_input and _ensure_opus_loaded()
        use_single_av = bool(opus_ready and not audio_source and self.options.single_process_av)
        self._expect_audio = opus_ready

        _acquire_high_res_timer()
        self._timer_acquired = True

        audio_tcp_port: Optional[int] = None
        if use_single_av:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(('127.0.0.1', 0))
            srv.listen(1)
            srv.settimeout(15.0)
            audio_tcp_port = srv.getsockname()[1]
            with self._proc_lock:
                self._audio_listen_sock = srv

        video_cmd = self._build_video_cmd(is_network, audio_tcp_port=audio_tcp_port)
        _log.debug('Starting FFmpeg video process: %s', ' '.join(video_cmd))
        video_proc = subprocess.Popen(
            video_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        with self._proc_lock:
            self._video_proc = video_proc
        if video_proc.stderr is not None:
            threading.Thread(
                target=self._drain_stderr,
                args=(video_proc.stderr,),
                daemon=True,
                name=f'stream-ffmpeg-stderr:{id(self):#x}',
            ).start()

        if opus_ready and use_single_av and audio_tcp_port is not None:
            self._audio_thread = threading.Thread(
                target=self._run_audio_tcp_loop,
                daemon=True,
                name=f'stream-audio-sender:{id(self):#x}',
            )
            self._audio_thread.start()
        elif opus_ready:
            audio_cmd = self._build_audio_cmd(is_network, source=audio_source)
            _log.debug('Starting FFmpeg audio process: %s', ' '.join(audio_cmd))
            audio_proc = subprocess.Popen(
                audio_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            with self._proc_lock:
                self._audio_proc = audio_proc
            self._audio_thread = threading.Thread(
                target=self._run_audio_loop,
                args=(audio_proc.stdout,),
                daemon=True,
                name=f'stream-audio-sender:{id(self):#x}',
            )
            self._audio_thread.start()
        elif self.options.include_audio and has_audio_input:
            _log.warning('Source has audio, but libopus could not be loaded; streaming video only.')

        self._video_thread = threading.Thread(
            target=self._run_video_loop,
            args=(video_proc, is_network),
            daemon=True,
            name=f'stream-video-sender:{id(self):#x}',
        )
        self._video_thread.start()
        return probe

    def _wait_start_barrier(self, *, is_video: bool) -> float:
        if is_video:
            self._video_ready.set()
            sibling = self._audio_ready if self._expect_audio else None
        else:
            self._audio_ready.set()
            sibling = self._video_ready

        if sibling is not None and not sibling.is_set():
            deadline = time.monotonic() + _AV_START_BARRIER_TIMEOUT_S
            while not sibling.is_set() and not self._stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sibling.wait(timeout=min(0.05, remaining))

        with self._clock_lock:
            if self._clock_origin_mono is None:
                now = time.monotonic()
                # Reuse an active sender clock origin so RTP/NTP stays monotonic across source switches.
                self._clock_origin_mono = self.sender.start_clock(now)
                self._epoch_mono = now
            return self._clock_origin_mono

    def _pace_to_media_time(self, media_time_s: float) -> float:
        """Sleep until ``media_time_s`` on the shared clock and return aligned media wall time."""
        while not self._pause_event.is_set() and not self._stop_event.is_set():
            time.sleep(0.05)
            with self._clock_lock:
                if self._epoch_mono is not None:
                    now_pause = time.monotonic()
                    candidate = now_pause - media_time_s
                    if candidate > self._epoch_mono:
                        self._epoch_mono = candidate

        with self._clock_lock:
            if self._clock_origin_mono is None or self._epoch_mono is None:
                now_init = time.monotonic()
                self._clock_origin_mono = self.sender.start_clock(now_init)
                self._epoch_mono = now_init
            epoch_mono = self._epoch_mono
            origin_mono = self._clock_origin_mono

        now = time.monotonic()
        target_mono = epoch_mono + media_time_s
        sleep_time = target_mono - now
        if sleep_time > 0:
            time.sleep(sleep_time)
        elif sleep_time < -_MAX_CATCHUP_S:
            # Re-anchor the shared clock forward after a real stall so queued frames never burst.
            with self._clock_lock:
                candidate = now - media_time_s
                if self._epoch_mono is None or candidate > self._epoch_mono:
                    self._epoch_mono = candidate
                epoch_mono = self._epoch_mono
                origin_mono = self._clock_origin_mono or epoch_mono

        return max(0.0, (epoch_mono + media_time_s) - origin_mono)

    def _put_video_item(self, item: Any) -> bool:
        while not self._stop_event.is_set():
            try:
                self._video_queue.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def _record_h264_keyframe(self, frame: bytes) -> None:
        nalus = split_annex_b_nalus(frame)
        has_sps = False
        has_pps = False
        has_idr = False
        for nalu in nalus:
            nal_type = _h264_nal_type(nalu)
            if nal_type == 7:
                self._cached_sps = nalu
                has_sps = True
            elif nal_type == 8:
                self._cached_pps = nalu
                has_pps = True
            elif nal_type == 5:
                has_idr = True
        if not has_idr:
            return
        if has_sps and has_pps:
            snapshot = frame
        elif self._cached_sps is not None and self._cached_pps is not None:
            snapshot = _join_annex_b_nalus([self._cached_sps, self._cached_pps]) + frame
        else:
            return
        with self._keyframe_lock:
            self._latest_keyframe = snapshot
        self._keyframe_ready.set()

    def activate(self) -> None:
        """Release a deferred streamer so its first buffered frames begin transmitting."""
        self._activated.set()

    def _wait_until_activated(self) -> bool:
        while not self._activated.is_set() and not self._stop_event.is_set():
            self._activated.wait(timeout=0.05)
        return not self._stop_event.is_set()

    def wait_for_first_frame(self, timeout: float = 10.0) -> bool:
        """Block until the first video frame is buffered, EOF/error occurs, or timeout expires."""
        deadline = time.monotonic() + max(0.0, timeout)
        while not self._first_video_ready.is_set() and not self._stop_event.is_set() and not self._finished:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._first_video_ready.wait(timeout=min(0.05, remaining))
        return self._first_video_ready.is_set() and not self._stop_event.is_set()

    def wait_for_keyframe(self, timeout: float = 10.0) -> bool:
        """Block until at least one decodable H.264 keyframe is cached or stop is requested."""
        deadline = time.monotonic() + max(0.0, timeout)
        while not self._keyframe_ready.is_set() and not self._stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._keyframe_ready.wait(timeout=min(0.1, remaining))
        return self._keyframe_ready.is_set() and not self._stop_event.is_set()

    def capture_preview_jpeg(self, *, max_width: int = 560, quality: int = 6) -> Optional[bytes]:
        """Decode the latest cached H.264 keyframe into a small JPEG thumbnail."""
        if self.options.codec != 'H264':
            return None
        with self._keyframe_lock:
            keyframe = self._latest_keyframe
        if not keyframe:
            return None
        return _decode_h264_keyframe_to_jpeg(
            keyframe,
            ffmpeg_executable=self.options.ffmpeg_executable,
            max_width=max_width,
            quality=quality,
        )

    def _run_video_reader(self, stdout: BinaryIO) -> None:
        try:
            frames: Iterator[bytes]
            if self.options.codec == 'VP8':
                frames = (frame for frame, _ in iter_ivf_frames(stdout))
            else:
                frames = iter(H264AccessUnitReader(stdout))

            capture_keyframes = self.options.codec == 'H264' and self.options.stream_preview
            for frame in frames:
                if self._stop_event.is_set():
                    break
                if capture_keyframes:
                    self._record_h264_keyframe(frame)
                if not self._put_video_item(frame):
                    break
        except Exception as exc:
            if not self._stop_event.is_set():
                self._error = exc
                _log.exception('Error reading video stream for %s', self.source)
        finally:
            self._video_ready.set()
            while True:
                try:
                    self._video_queue.put_nowait(_QUEUE_EOF)
                    break
                except queue.Full:
                    if self._stop_event.is_set():
                        break
                    try:
                        self._video_queue.get_nowait()
                    except queue.Empty:
                        pass

    def _run_video_loop(self, proc: subprocess.Popen[bytes], is_network: bool) -> None:
        del is_network
        frame_duration = 1.0 / max(1.0, self.effective_fps)
        stdout = proc.stdout
        try:
            if stdout is None:
                raise RuntimeError('FFmpeg video stdout pipe is unavailable')

            reader = threading.Thread(
                target=self._run_video_reader,
                args=(stdout,),
                daemon=True,
                name=f'stream-video-reader:{id(self):#x}',
            )
            self._video_reader_thread = reader
            reader.start()

            frame_index = 0
            started = False
            while not self._stop_event.is_set():
                try:
                    item = self._video_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if item is _QUEUE_EOF:
                    break

                if not started:
                    started = True
                    self._first_video_ready.set()
                    if not self._wait_until_activated():
                        break
                    self._wait_start_barrier(is_video=True)
                    if self._stop_event.is_set():
                        break

                media_time_s = frame_index * frame_duration
                aligned_time_s = self._pace_to_media_time(media_time_s)
                if self._stop_event.is_set():
                    break

                rtp_ts = int(round(aligned_time_s * _RTP_VIDEO_CLOCK_RATE)) & 0xFFFFFFFF
                self.sender.send_video_frame(
                    item,
                    frame_duration,
                    rtp_timestamp=rtp_ts,
                    media_time_s=aligned_time_s,
                )
                frame_index += 1
        except Exception as exc:
            if not self._stop_event.is_set():
                self._error = exc
                _log.exception('Error in video streaming loop for %s', self.source)
        finally:
            self._video_ready.set()
            self._cleanup_procs()
            if proc.returncode not in (None, 0) and not self._stop_event.is_set() and self._error is None:
                if self._stderr_tail:
                    _log.warning(
                        'FFmpeg video process exited with code %s: %s',
                        proc.returncode,
                        ' | '.join(self._stderr_tail)[-400:],
                    )
            self._finished = True
            self._fire_after()

    def _drain_stderr(self, pipe: BinaryIO) -> None:
        try:
            for raw_line in iter(pipe.readline, b''):
                line = raw_line.decode('utf-8', 'replace').strip()
                if line:
                    self._stderr_tail.append(line)
        except Exception:
            pass

    def _run_audio_tcp_loop(self) -> None:
        with self._proc_lock:
            srv = self._audio_listen_sock
        if srv is None:
            return
        conn: Optional[socket.socket] = None
        stream: Optional[BinaryIO] = None
        try:
            conn, addr = srv.accept()
            if addr[0] != '127.0.0.1':
                conn.close()
                return
            try:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, _AUDIO_TCP_RCVBUF)
            except OSError:
                pass
            with self._proc_lock:
                self._audio_conn = conn
                self._audio_listen_sock = None
            try:
                srv.close()
            except OSError:
                pass
            stream = conn.makefile('rb', buffering=0)
            self._run_audio_loop(stream)
        except OSError as exc:
            if not self._stop_event.is_set():
                _log.debug('Audio loopback listener stopped: %s', exc)
        finally:
            self._audio_ready.set()
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

    def _run_audio_loop(self, stdout: Optional[BinaryIO]) -> None:
        if stdout is None:
            self._audio_ready.set()
            return
        frame_bytes = opus.Encoder.FRAME_SIZE
        frame_duration = opus.Encoder.FRAME_LENGTH / 1000.0
        try:
            encoder = opus.Encoder(
                application='audio',
                bitrate=self.options.audio_bitrate_kbps,
                fec=True,
                expected_packet_loss=0.15,
                bandwidth='full',
                signal_type='music',
            )
        except Exception as exc:
            _log.warning('Failed to initialize Opus encoder for stream audio: %s', exc)
            self._audio_ready.set()
            return

        frame_index = 0
        started = False
        try:
            while not self._stop_event.is_set():
                pcm = _read_exact(stdout, frame_bytes)
                if len(pcm) < frame_bytes:
                    break

                if not started:
                    started = True
                    if not self._wait_until_activated():
                        break
                    self._wait_start_barrier(is_video=False)
                    if self._stop_event.is_set():
                        break

                audio_level = _audio_level_from_pcm(pcm)
                encoded = encoder.encode(pcm, opus.Encoder.SAMPLES_PER_FRAME)

                media_time_s = frame_index * frame_duration
                aligned_time_s = self._pace_to_media_time(media_time_s)
                if self._stop_event.is_set():
                    break

                rtp_ts = int(round(aligned_time_s * _RTP_AUDIO_CLOCK_RATE)) & 0xFFFFFFFF
                self.sender.send_audio_packet(
                    encoded,
                    audio_level=audio_level,
                    rtp_timestamp=rtp_ts,
                    media_time_s=aligned_time_s,
                )
                frame_index += 1
        except Exception as exc:
            if not self._stop_event.is_set():
                _log.debug('Audio streaming loop stopped: %s', exc)
        finally:
            self._audio_ready.set()
            if self._audio_only_fallback and not self._stop_event.is_set():
                # Close the synthetic 2x2 lavfi video source once the audio-only input ends.
                self._cleanup_procs()

    def _terminate_proc(self, proc: Optional[subprocess.Popen[bytes]], *, close_pipes: bool = False) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        pass
        except OSError:
            pass
        if close_pipes:
            self._close_proc_pipes(proc)

    @staticmethod
    def _close_proc_pipes(proc: Optional[subprocess.Popen[bytes]]) -> None:
        if proc is None:
            return
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    def _cleanup_procs(self) -> List[subprocess.Popen[bytes]]:
        with self._proc_lock:
            video_proc = self._video_proc
            audio_proc = self._audio_proc
            listen_sock = self._audio_listen_sock
            audio_conn = self._audio_conn
            self._video_proc = None
            self._audio_proc = None
            self._audio_listen_sock = None
            self._audio_conn = None
            release_timer = self._timer_acquired
            self._timer_acquired = False
        for sock in (audio_conn, listen_sock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        # Terminate child processes before closing pipes so reader threads exit on EOF
        # instead of deadlocking on Windows CRT file descriptor locks during pipe.close().
        terminated: List[subprocess.Popen[bytes]] = []
        for proc in (video_proc, audio_proc):
            if proc is not None:
                self._terminate_proc(proc, close_pipes=False)
                terminated.append(proc)
        if release_timer:
            _release_high_res_timer()
        return terminated

    def _fire_after(self) -> None:
        if self._after_called or self.after is None:
            return
        self._after_called = True
        try:
            self.after(self._error)
        except Exception:
            _log.exception('Error calling stream after callback')

    def stop(self) -> None:
        self._stop_event.set()
        self._pause_event.set()
        self._activated.set()
        self._keyframe_ready.set()
        terminated = self._cleanup_procs()
        current = threading.current_thread()
        threads = (self._video_reader_thread, self._video_thread, self._audio_thread)
        all_stopped = True
        for thread in threads:
            if thread is not None and thread is not current and thread.is_alive():
                thread.join(timeout=2.0)
                if thread.is_alive():
                    all_stopped = False
        if all_stopped:
            for proc in terminated:
                self._close_proc_pipes(proc)
        self._finished = True


def _decode_h264_keyframe_to_jpeg(
    keyframe: bytes,
    *,
    ffmpeg_executable: str = 'ffmpeg',
    max_width: int = 560,
    quality: int = 6,
) -> Optional[bytes]:
    width = max(160, int(max_width))
    q_val = max(2, min(31, int(quality)))
    cmd = [
        ffmpeg_executable,
        '-hide_banner',
        '-loglevel',
        'error',
        '-f',
        'h264',
        '-i',
        'pipe:0',
        '-frames:v',
        '1',
        '-vf',
        f"scale='min({width},iw)':-2",
        '-q:v',
        str(q_val),
        '-f',
        'image2pipe',
        '-vcodec',
        'mjpeg',
        'pipe:1',
    ]
    try:
        proc = subprocess.run(
            cmd,
            input=keyframe,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _log.debug('Failed to render stream preview JPEG: %s', exc)
        return None
    if proc.returncode != 0 or not proc.stdout.startswith(b'\xff\xd8\xff'):
        err = proc.stderr.decode('utf-8', 'replace').strip()
        if err:
            _log.debug('FFmpeg preview decode failed (%s): %s', proc.returncode, err[:200])
        return None
    return proc.stdout


def _escape_drawtext(text: str) -> str:
    return text.replace('\\', '\\\\').replace(':', r'\:').replace("'", r"\'").replace('%', r'\%')


def _build_slate_ffmpeg_cmd(
    *,
    ffmpeg_executable: str,
    text: str,
    subtitle: Optional[str],
    width: int,
    height: int,
    fps: int,
    codec: str,
    spinner: bool,
    duration_seconds: float,
    with_text: bool,
    watermark: Optional[str] = None,
) -> List[str]:
    gop = max(1, min(int(round(fps)), int(round(fps * duration_seconds))))
    cmd = [ffmpeg_executable, '-y', '-hide_banner', '-loglevel', 'error']

    if spinner:
        ring = max(64, min(140, int(round(min(width, height) * 0.145))))
        ring -= ring % 2
        cx = ring / 2.0
        cy = ring / 2.0
        r_in = ring * 0.317
        r_out = ring * 0.413
        dist = f'hypot(X-{cx},Y-{cy})'
        angle = f'mod((atan2(Y-{cy},X-{cx})+PI)/(2*PI)-T/{duration_seconds:.2f},1)'
        in_ring = f'between({dist},{r_in:.2f},{r_out:.2f})'
        arc = f'pow({angle},3)'
        r_expr = f'if({in_ring},88+154*{arc},17)'
        g_expr = f'if({in_ring},101+142*{arc},19)'
        b_expr = f'if({in_ring},242+3*{arc},24)'
        a_expr = f'if({in_ring},70+185*{arc},0)'
        ring_y = (height // 2 - int(ring * 0.83)) if with_text else ((height - ring) // 2)
        cmd.extend(['-f', 'lavfi', '-i', f'color=c=#111318:s={width}x{height}:r={fps}:d={duration_seconds:.2f}'])
        cmd.extend(['-f', 'lavfi', '-i', f'color=c=black@0.0:s={ring}x{ring}:r={fps}:d={duration_seconds:.2f}'])
        fc = (
            f'[0:v]format=rgba[bg];'
            f"[1:v]format=rgba,geq=r='{r_expr}':g='{g_expr}':b='{b_expr}':a='{a_expr}'[sp];"
            f'[bg][sp]overlay=(W-w)/2:{ring_y}'
        )
        if with_text and text:
            safe_text = _escape_drawtext(text)
            font_sz = max(20, int(round(height * 0.056)))
            text_y = height // 2 + int(round(height * 0.058))
            fc += f",drawtext=text='{safe_text}':fontsize={font_sz}:fontcolor=0xF2F3F5:x=(w-text_w)/2:y={text_y}"
        if with_text and watermark:
            safe_wm = _escape_drawtext(watermark)
            wm_sz = max(12, int(round(height * 0.024)))
            wm_pad_x = max(16, int(round(width * 0.022)))
            wm_pad_y = max(12, int(round(height * 0.030)))
            fc += (
                f",drawtext=text='{safe_wm}':fontsize={wm_sz}:fontcolor=0xF2F3F5@0.38:"
                f"x=w-text_w-{wm_pad_x}:y=h-text_h-{wm_pad_y}"
            )
        fc += ',format=yuv420p[out]'
        cmd.extend(['-filter_complex', fc, '-map', '[out]'])
    else:
        # Animated standby backdrop: breathing radial glow, waving signal bars, sweeping shimmer line, fading subtitle.
        gw = max(80, min(160, width // 8))
        gw -= gw % 2
        gh = max(48, min(90, height // 8))
        gh -= gh % 2
        gcx, gcy = gw / 2.0, gh / 2.0
        g_rx = max(16.0, gw * 0.288)
        g_ry = max(12.0, gh * 0.344)
        g_rad = f'exp(-(pow((X-{gcx})/{g_rx:.1f},2)+pow((Y-{gcy})/{g_ry:.1f},2)))'
        g_pulse = f'(0.65+0.35*sin(2*PI*T/{duration_seconds:.2f}))'
        g_r = f'17+26*{g_rad}*{g_pulse}'
        g_g = f'19+30*{g_rad}*{g_pulse}'
        g_b = f'24+78*{g_rad}*{g_pulse}'

        scale_f = height / 720.0
        pw = max(100, int(round(200 * scale_f)))
        pw -= pw % 2
        ph = max(32, int(round(64 * scale_f)))
        ph -= ph % 2
        pcy = ph / 2.0
        half_w = max(2, int(round(6 * scale_f)))
        bar_base = max(4.0, 8.0 * scale_f)
        bar_amp = max(6.0, 17.0 * scale_f)
        bars_cond = []
        for idx, frac in enumerate((0.14, 0.32, 0.50, 0.68, 0.86)):
            cx = int(round(pw * frac))
            phase = round(idx * 0.9, 2)
            hh = f'({bar_base:.1f}+{bar_amp:.1f}*(0.5+0.5*sin(2*PI*T/{duration_seconds:.2f}-{phase})))'
            bars_cond.append(f'(lte(abs(X-{cx}),{half_w})*lte(abs(Y-{pcy:.1f}),{hh}))')
        bar_mask = 'min(1,' + '+'.join(bars_cond) + ')'
        denom = max(12.0, 28.0 * scale_f)
        b_a = f'if({bar_mask},235,0)'
        b_r = f'if({bar_mask},88+75*(1-abs(Y-{pcy:.1f})/{denom:.1f}),17)'
        b_g = f'if({bar_mask},101+80*(1-abs(Y-{pcy:.1f})/{denom:.1f}),19)'
        b_b = f'if({bar_mask},242+10*(1-abs(Y-{pcy:.1f})/{denom:.1f}),24)'

        sw = max(160, int(round(width * 0.281)))
        sw -= sw % 2
        sh = max(2, int(round(4 * scale_f)))
        sh -= sh % 2
        s_spread = max(24.0, sw * 0.161)
        s_pos = f'(0.5-0.5*cos(2*PI*T/{duration_seconds:.2f}))*{sw}'
        s_glow = f'exp(-pow((X-{s_pos})/{s_spread:.1f},2))'
        s_r = f'min(255,48+180*{s_glow})'
        s_g = f'min(255,56+160*{s_glow})'
        s_b = f'min(255,112+143*{s_glow})'

        bars_y = (
            (height // 2 - int(round(116 * scale_f)))
            if with_text
            else (height // 2 - ph // 2 - int(round(14 * scale_f)))
        )
        line_y = (height // 2 + int(round(38 * scale_f))) if with_text else (height // 2 + int(round(28 * scale_f)))

        cmd.extend(['-f', 'lavfi', '-i', f'color=c=#111318:s={gw}x{gh}:r={fps}:d={duration_seconds:.2f}'])
        cmd.extend(['-f', 'lavfi', '-i', f'color=c=black@0.0:s={pw}x{ph}:r={fps}:d={duration_seconds:.2f}'])
        cmd.extend(['-f', 'lavfi', '-i', f'color=c=#111318:s={sw}x{sh}:r={fps}:d={duration_seconds:.2f}'])
        fc = (
            f"[0:v]format=rgb24,geq=r='{g_r}':g='{g_g}':b='{g_b}',scale={width}:{height}:flags=bilinear,format=rgba[bg];"
            f"[1:v]format=rgba,geq=r='{b_r}':g='{b_g}':b='{b_b}':a='{b_a}'[bars];"
            f"[2:v]format=rgb24,geq=r='{s_r}':g='{s_g}':b='{s_b}',format=rgba[line];"
            f'[bg][bars]overlay=(W-w)/2:{bars_y}[t1];'
            f'[t1][line]overlay=(W-w)/2:{line_y}'
        )
        if with_text and text:
            safe_text = _escape_drawtext(text)
            font_sz = max(28, int(round(height * 0.089)))
            text_y = height // 2 - int(round(42 * scale_f))
            fc += f",drawtext=text='{safe_text}':fontsize={font_sz}:fontcolor=0xF2F3F5:x=(w-text_w)/2:y={text_y}"
        if with_text and subtitle:
            safe_sub = _escape_drawtext(subtitle)
            sub_sz = max(14, int(round(height * 0.033)))
            sub_y = height // 2 + int(round(64 * scale_f))
            sub_alpha = f'0.42+0.50*(0.5+0.5*sin(2*PI*t/{duration_seconds:.2f}))'
            fc += (
                f",drawtext=text='{safe_sub}':fontsize={sub_sz}:fontcolor=0xA5B4FC:"
                f"alpha='{sub_alpha}':x=(w-text_w)/2:y={sub_y}"
            )
        if with_text and watermark:
            safe_wm = _escape_drawtext(watermark)
            wm_sz = max(12, int(round(height * 0.024)))
            wm_pad_x = max(16, int(round(width * 0.022)))
            wm_pad_y = max(12, int(round(height * 0.030)))
            fc += (
                f",drawtext=text='{safe_wm}':fontsize={wm_sz}:fontcolor=0xF2F3F5@0.38:"
                f"x=w-text_w-{wm_pad_x}:y=h-text_h-{wm_pad_y}"
            )
        fc += ',format=yuv420p[out]'
        cmd.extend(['-filter_complex', fc, '-map', '[out]'])

    if codec == 'VP8':
        cmd.extend(
            [
                '-c:v',
                'libvpx',
                '-deadline',
                'realtime',
                '-cpu-used',
                '8',
                '-lag-in-frames',
                '0',
                '-b:v',
                '600k',
                '-g',
                str(gop),
                '-keyint_min',
                str(gop),
                '-f',
                'ivf',
                'pipe:1',
            ]
        )
    else:
        cmd.extend(
            [
                '-c:v',
                'libx264',
                '-preset',
                'ultrafast',
                '-tune',
                'zerolatency',
                '-profile:v',
                'baseline',
                '-bf',
                '0',
                '-pix_fmt',
                'yuv420p',
                '-x264-params',
                'aud=1:repeat-headers=1:scenecut=0',
                '-g',
                str(gop),
                '-keyint_min',
                str(gop),
                '-f',
                'h264',
                'pipe:1',
            ]
        )
    return cmd


def generate_slate_frames(
    text: str = 'No Live',
    *,
    subtitle: Optional[str] = None,
    width: int = 1280,
    height: int = 720,
    fps: int = 25,
    codec: str = 'H264',
    spinner: bool = False,
    duration_seconds: Optional[float] = None,
    watermark: Optional[str] = None,
    ffmpeg_executable: str = 'ffmpeg',
) -> List[bytes]:
    """Generate and cache a looping encoded idle or loading slate via FFmpeg ``lavfi``."""
    norm_codec = normalize_video_codec(codec)
    w = max(160, int(width) - (int(width) % 2))
    h = max(120, int(height) - (int(height) % 2))
    safe_fps = max(1, min(60, int(fps)))
    default_dur = 1.0 if spinner else 2.0
    dur = max(0.5, min(4.0, float(default_dur if duration_seconds is None else duration_seconds)))
    cache_key = (
        ffmpeg_executable,
        norm_codec,
        w,
        h,
        safe_fps,
        text,
        subtitle,
        bool(spinner),
        round(dur, 2),
        watermark,
    )
    with _SLATE_CACHE_LOCK:
        cached = _SLATE_CACHE.get(cache_key)
        if cached is not None:
            return cached

    stdout = b''
    last_err = ''
    for with_text in (True, False):
        cmd = _build_slate_ffmpeg_cmd(
            ffmpeg_executable=ffmpeg_executable,
            text=text,
            subtitle=subtitle,
            width=w,
            height=h,
            fps=safe_fps,
            codec=norm_codec,
            spinner=spinner,
            duration_seconds=dur,
            with_text=with_text,
            watermark=watermark,
        )
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, check=False)
        if proc.returncode == 0 and proc.stdout:
            stdout = proc.stdout
            break
        last_err = proc.stderr.decode('utf-8', 'replace').strip()
        if with_text:
            _log.debug('Slate drawtext failed, retrying without text overlay: %s', last_err[:200])

    if not stdout:
        raise RuntimeError(f'Failed to generate slate frames via FFmpeg: {last_err[:300]}')

    import io

    stream = io.BytesIO(stdout)
    if norm_codec == 'VP8':
        frames = [frame for frame, _ in iter_ivf_frames(stream)]
    else:
        frames = list(H264AccessUnitReader(stream))
    if not frames:
        raise RuntimeError('FFmpeg produced no frames for slate clip')

    with _SLATE_CACHE_LOCK:
        _SLATE_CACHE[cache_key] = frames
    return frames


class LoopingSlateStreamer:
    """Loops pre-encoded slate frames and Opus silence over an existing :class:`RtpMediaSender`."""

    def __init__(
        self,
        frames: Sequence[bytes],
        sender: RtpMediaSender,
        *,
        width: int = 1280,
        height: int = 720,
        fps: int = 25,
        codec: str = 'H264',
        include_audio: bool = True,
        ffmpeg_executable: str = 'ffmpeg',
        after: Optional[Callable[[Optional[Exception]], Any]] = None,
    ) -> None:
        if not frames:
            raise ValueError('frames must not be empty')
        self._frames = list(frames)
        self.sender = sender
        self.effective_width = int(width)
        self.effective_height = int(height)
        self.effective_fps = float(max(1, fps))
        self.codec = normalize_video_codec(codec)
        self.include_audio = include_audio
        self.ffmpeg_executable = ffmpeg_executable
        self.after = after
        self.probe_info = MediaProbeInfo(
            has_video=True,
            has_audio=include_audio,
            video_codec=self.codec.lower(),
            audio_codec='opus' if include_audio else None,
            width=self.effective_width,
            height=self.effective_height,
            fps=self.effective_fps,
        )

        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._clock_lock = threading.Lock()
        self._clock_origin_mono: Optional[float] = None
        self._epoch_mono: Optional[float] = None
        self._video_thread: Optional[threading.Thread] = None
        self._audio_thread: Optional[threading.Thread] = None
        self._timer_acquired = False
        self._finished = False
        self._after_called = False
        self._preview_keyframe: Optional[bytes] = self._frames[0] if self.codec == 'H264' else None

    def is_running(self) -> bool:
        return not self._finished and self._video_thread is not None and self._video_thread.is_alive()

    def is_paused(self) -> bool:
        return not self._pause_event.is_set()

    def pause(self) -> None:
        self._pause_event.clear()

    def resume(self) -> None:
        self._pause_event.set()

    def wait_for_keyframe(self, timeout: float = 10.0) -> bool:
        del timeout
        return bool(self._preview_keyframe) and not self._stop_event.is_set()

    def capture_preview_jpeg(self, *, max_width: int = 560, quality: int = 6) -> Optional[bytes]:
        if self.codec != 'H264' or not self._preview_keyframe:
            return None
        return _decode_h264_keyframe_to_jpeg(
            self._preview_keyframe,
            ffmpeg_executable=self.ffmpeg_executable,
            max_width=max_width,
            quality=quality,
        )

    def _pace(self, media_time_s: float) -> float:
        while not self._pause_event.is_set() and not self._stop_event.is_set():
            time.sleep(0.05)
            with self._clock_lock:
                if self._epoch_mono is not None:
                    candidate = time.monotonic() - media_time_s
                    if candidate > self._epoch_mono:
                        self._epoch_mono = candidate

        with self._clock_lock:
            if self._clock_origin_mono is None or self._epoch_mono is None:
                now_init = time.monotonic()
                self._clock_origin_mono = self.sender.start_clock(now_init)
                self._epoch_mono = now_init
            epoch_mono = self._epoch_mono
            origin_mono = self._clock_origin_mono

        now = time.monotonic()
        target_mono = epoch_mono + media_time_s
        sleep_time = target_mono - now
        if sleep_time > 0:
            time.sleep(sleep_time)
        elif sleep_time < -_MAX_CATCHUP_S:
            with self._clock_lock:
                candidate = now - media_time_s
                if self._epoch_mono is None or candidate > self._epoch_mono:
                    self._epoch_mono = candidate
                epoch_mono = self._epoch_mono
                origin_mono = self._clock_origin_mono or epoch_mono

        return max(0.0, (epoch_mono + media_time_s) - origin_mono)

    def start(self) -> MediaProbeInfo:
        if self._video_thread is not None:
            raise RuntimeError('LoopingSlateStreamer has already been started')
        _acquire_high_res_timer()
        self._timer_acquired = True
        now = time.monotonic()
        self._clock_origin_mono = self.sender.start_clock(now)
        self._epoch_mono = now
        self._video_thread = threading.Thread(
            target=self._run_video_loop,
            daemon=True,
            name=f'slate-video-sender:{id(self):#x}',
        )
        self._video_thread.start()
        if self.include_audio:
            self._audio_thread = threading.Thread(
                target=self._run_audio_loop,
                daemon=True,
                name=f'slate-audio-sender:{id(self):#x}',
            )
            self._audio_thread.start()
        return self.probe_info

    def _run_video_loop(self) -> None:
        frame_duration = 1.0 / self.effective_fps
        frame_index = 0
        count = len(self._frames)
        try:
            while not self._stop_event.is_set():
                aligned_time_s = self._pace(frame_index * frame_duration)
                if self._stop_event.is_set():
                    break
                rtp_ts = int(round(aligned_time_s * _RTP_VIDEO_CLOCK_RATE)) & 0xFFFFFFFF
                self.sender.send_video_frame(
                    self._frames[frame_index % count],
                    frame_duration,
                    rtp_timestamp=rtp_ts,
                    media_time_s=aligned_time_s,
                )
                frame_index += 1
        finally:
            if self._timer_acquired:
                self._timer_acquired = False
                _release_high_res_timer()
            self._finished = True
            if not self._after_called and self.after is not None:
                self._after_called = True
                try:
                    self.after(None)
                except Exception:
                    _log.exception('Error calling slate after callback')

    def _run_audio_loop(self) -> None:
        frame_duration = opus.Encoder.FRAME_LENGTH / 1000.0
        frame_index = 0
        while not self._stop_event.is_set():
            aligned_time_s = self._pace(frame_index * frame_duration)
            if self._stop_event.is_set():
                break
            rtp_ts = int(round(aligned_time_s * _RTP_AUDIO_CLOCK_RATE)) & 0xFFFFFFFF
            self.sender.send_audio_packet(
                opus.OPUS_SILENCE,
                audio_level=RTP_AUDIO_LEVEL_SILENCE,
                rtp_timestamp=rtp_ts,
                media_time_s=aligned_time_s,
            )
            frame_index += 1

    def stop(self) -> None:
        self._stop_event.set()
        self._pause_event.set()
        current = threading.current_thread()
        for thread in (self._video_thread, self._audio_thread):
            if thread is not None and thread is not current and thread.is_alive():
                thread.join(timeout=2.0)
        self._finished = True
