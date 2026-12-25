import asyncio
import json
import logging
import os
import subprocess
import sys
from urllib.parse import urlparse

# Prioritize the local forked discord.py-self checkout.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discord
from discord.ext import commands

DEFAULT_STREAM_URL = os.environ.get('STREAM_URL', '').strip()
DEFAULT_AUDIO_TARGET = os.environ.get('AUDIO_TARGET', 'stream').strip().lower() or 'stream'
DEFAULT_RTCP_SR = os.environ.get('RTCP_SR', '1').strip().lower() not in ('0', 'false', 'no')
DEFAULT_STREAM_PREVIEW = os.environ.get('STREAM_PREVIEW', '1').strip().lower() not in ('0', 'false', 'no')
DEFAULT_AUDIO_VISUALIZER = os.environ.get('AUDIO_VISUALIZER', 'bars').strip().lower() or 'bars'
DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0'
)
YTDLP_HOST_SUFFIXES = (
    'youtube.com',
    'youtu.be',
    'music.youtube.com',
    'twitch.tv',
    'kick.com',
    'tiktok.com',
    'vimeo.com',
    'facebook.com',
    'fb.watch',
    'instagram.com',
    'x.com',
    'twitter.com',
    'dailymotion.com',
    'bilibili.com',
)
DIRECT_MEDIA_EXTS = ('.m3u8', '.m3u', '.mpd', '.ts', '.mp4', '.mkv', '.webm', '.mov', '.flv', '.avi', '.mp3', '.aac')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)-8s %(name)s %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
)
logging.getLogger('discord.voice_state').setLevel(logging.DEBUG)
logging.getLogger('discord.stream_client').setLevel(logging.DEBUG)
logging.getLogger('discord.video_player').setLevel(logging.DEBUG)


def _load_env_file(path: str = '.env') -> None:
    if not os.path.isfile(path):
        return
    with open(path, 'r', encoding='utf-8') as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_env_file()

TOKEN = os.environ.get('DISCORD_TOKEN', '').strip()
if not TOKEN:
    raise SystemExit('Missing DISCORD_TOKEN environment variable (set it in your shell or .env file).')

OWNER_ID_RAW = os.environ.get('OWNER_ID', '').strip()
ALLOWED_OWNER_ID = int(OWNER_ID_RAW) if OWNER_ID_RAW.isdigit() else None
YTDLP_BIN = os.environ.get('YTDLP_BIN', 'yt-dlp').strip() or 'yt-dlp'
YTDLP_COOKIES = os.environ.get('YTDLP_COOKIES', '').strip()

STREAM_OPTIONS = discord.StreamOptions(
    width=1920,
    height=1080,
    fps=60,
    bitrate_kbps=2000,
    max_bitrate_kbps=3500,
    codec='H264',
    hardware_acceleration=False,
    include_audio=True,
    keyframe_interval_seconds=1.0,
    rtcp_sender_reports=DEFAULT_RTCP_SR,
    stream_preview=DEFAULT_STREAM_PREVIEW,
    user_agent=DEFAULT_USER_AGENT,
    match_source=True,
    live_start_index=-2,
    single_process_av=True,
    audio_target=DEFAULT_AUDIO_TARGET,
    audio_visualizer=DEFAULT_AUDIO_VISUALIZER,
)

bot = commands.Bot(
    command_prefix='!',
    self_bot=ALLOWED_OWNER_ID is None,
    user_bot=ALLOWED_OWNER_ID is not None,
)
active_streams: dict[int, discord.StreamClient] = {}


def _is_authorized(ctx: commands.Context) -> bool:
    if bot.user and ctx.author.id == bot.user.id:
        return True
    if ALLOWED_OWNER_ID is not None and ctx.author.id == ALLOWED_OWNER_ID:
        return True
    return False


def _should_use_ytdlp(target: str) -> bool:
    stripped = target.strip()
    if stripped.lower().startswith(('ytsearch:', 'ytsearch1:', 'scsearch:')):
        return True
    parsed = urlparse(stripped)
    if parsed.scheme not in ('http', 'https'):
        return not os.path.exists(stripped)
    path_lower = parsed.path.lower()
    if path_lower.endswith(DIRECT_MEDIA_EXTS):
        return False
    host = (parsed.hostname or '').lower()
    return any(host == suffix or host.endswith('.' + suffix) for suffix in YTDLP_HOST_SUFFIXES)


def _resolve_with_ytdlp_sync(target: str) -> dict[str, object]:
    query = target.strip()
    parsed = urlparse(query)
    if parsed.scheme not in ('http', 'https') and not query.lower().startswith(('ytsearch:', 'ytsearch1:')):
        query = f'ytsearch1:{query}'

    cmd = [
        YTDLP_BIN,
        '--no-playlist',
        '--no-warnings',
        '-f',
        'bestvideo[vcodec^=avc1][height<=720]+bestaudio/best[vcodec^=avc1][height<=720]/best[height<=720]/best',
        '--dump-single-json',
    ]
    if YTDLP_COOKIES and os.path.isfile(YTDLP_COOKIES):
        cmd.extend(['--cookies', YTDLP_COOKIES])
    cmd.append(query)

    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False)
    if proc.returncode != 0 or not proc.stdout:
        stderr_text = proc.stderr.decode('utf-8', 'replace').strip()
        raise RuntimeError(f'yt-dlp failed ({proc.returncode}): {stderr_text[:300]}')

    data = json.loads(proc.stdout.decode('utf-8', 'replace'))
    if 'entries' in data and data['entries']:
        data = data['entries'][0]

    video_url: str | None = None
    audio_url: str | None = None
    user_agent: str | None = None
    fps: float | None = data.get('fps')

    requested = data.get('requested_formats')
    if isinstance(requested, list) and requested:
        for fmt in requested:
            vcodec = fmt.get('vcodec') or 'none'
            acodec = fmt.get('acodec') or 'none'
            fmt_url = fmt.get('url')
            if not fmt_url:
                continue
            headers = fmt.get('http_headers') or {}
            if not user_agent and isinstance(headers, dict):
                user_agent = headers.get('User-Agent')
            if vcodec != 'none' and not video_url:
                video_url = fmt_url
                if fmt.get('fps'):
                    fps = fmt.get('fps')
            elif acodec != 'none' and not audio_url:
                audio_url = fmt_url
    else:
        video_url = data.get('url')
        headers = data.get('http_headers') or {}
        if isinstance(headers, dict):
            user_agent = headers.get('User-Agent')

    if not video_url:
        raise RuntimeError('yt-dlp did not return a playable video URL.')

    return {
        'video_url': video_url,
        'audio_url': audio_url,
        'title': data.get('title') or target,
        'is_live': bool(data.get('is_live')),
        'fps': fps,
        'user_agent': user_agent or DEFAULT_USER_AGENT,
    }


async def _prepare_stream(target: str, *, audio_target: str = 'stream') -> tuple[str, str, discord.StreamOptions, bool]:
    if not _should_use_ytdlp(target):
        base = discord.StreamOptions(
            width=STREAM_OPTIONS.width,
            height=STREAM_OPTIONS.height,
            fps=STREAM_OPTIONS.fps,
            bitrate_kbps=STREAM_OPTIONS.bitrate_kbps,
            max_bitrate_kbps=STREAM_OPTIONS.max_bitrate_kbps,
            codec=STREAM_OPTIONS.codec,
            hardware_acceleration=STREAM_OPTIONS.hardware_acceleration,
            include_audio=STREAM_OPTIONS.include_audio,
            keyframe_interval_seconds=STREAM_OPTIONS.keyframe_interval_seconds,
            rtcp_sender_reports=STREAM_OPTIONS.rtcp_sender_reports,
            stream_preview=STREAM_OPTIONS.stream_preview,
            user_agent=STREAM_OPTIONS.user_agent,
            match_source=STREAM_OPTIONS.match_source,
            live_start_index=STREAM_OPTIONS.live_start_index,
            single_process_av=STREAM_OPTIONS.single_process_av,
            audio_target=audio_target,
            audio_visualizer=STREAM_OPTIONS.audio_visualizer,
        )
        return target, target, base, False

    resolved = await asyncio.to_thread(_resolve_with_ytdlp_sync, target)

    opts = discord.StreamOptions(
        width=STREAM_OPTIONS.width,
        height=STREAM_OPTIONS.height,
        fps=STREAM_OPTIONS.fps,
        bitrate_kbps=STREAM_OPTIONS.bitrate_kbps,
        max_bitrate_kbps=STREAM_OPTIONS.max_bitrate_kbps,
        codec=STREAM_OPTIONS.codec,
        hardware_acceleration=STREAM_OPTIONS.hardware_acceleration,
        include_audio=True,
        keyframe_interval_seconds=STREAM_OPTIONS.keyframe_interval_seconds,
        rtcp_sender_reports=STREAM_OPTIONS.rtcp_sender_reports,
        stream_preview=STREAM_OPTIONS.stream_preview,
        user_agent=str(resolved['user_agent']),
        audio_source=str(resolved['audio_url']) if resolved.get('audio_url') else None,
        match_source=True,
        live_start_index=STREAM_OPTIONS.live_start_index,
        single_process_av=STREAM_OPTIONS.single_process_av,
        audio_target=audio_target,
        audio_visualizer=STREAM_OPTIONS.audio_visualizer,
    )
    return str(resolved['video_url']), str(resolved['title']), opts, True


def _parse_live_args(raw: str) -> tuple[str, str]:
    stripped = raw.strip()
    audio_target = STREAM_OPTIONS.audio_target
    if stripped.startswith('--mic '):
        return 'mic', stripped[6:].strip()
    if stripped == '--mic':
        return 'mic', ''
    if stripped.startswith('--stream '):
        return 'stream', stripped[9:].strip()
    if stripped == '--stream':
        return 'stream', ''
    return audio_target, stripped


async def _ensure_voice(ctx: commands.Context) -> discord.VideoVoiceClient | None:
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send('Join a voice channel first.')
        return None

    target_channel = ctx.author.voice.channel
    vc = ctx.guild.voice_client if ctx.guild else None
    if vc is None:
        vc = await target_channel.connect(cls=discord.VideoVoiceClient, self_deaf=True)
    elif not isinstance(vc, discord.VideoVoiceClient):
        await vc.disconnect(force=True)
        vc = await target_channel.connect(cls=discord.VideoVoiceClient, self_deaf=True)
    elif vc.channel.id != target_channel.id:
        await vc.move_to(target_channel)

    if isinstance(target_channel, discord.StageChannel) and ctx.guild and ctx.guild.me:
        try:
            await ctx.guild.me.edit(suppress=False)
        except Exception:
            pass
    return vc


@bot.event
async def on_ready() -> None:
    print(f'Ready as {bot.user} ({bot.user.id if bot.user else "?"})')
    if DEFAULT_STREAM_URL:
        print(f'Default stream URL: {DEFAULT_STREAM_URL}')
    print('Commands: !live [--stream|--mic] [url or query] | !cam <url or query> | !status | !stop | !leave')


async def _ensure_stream_client(guild_id: int, vc: discord.VideoVoiceClient) -> discord.StreamClient:
    existing = active_streams.get(guild_id)
    if existing is not None and existing.is_connected() and existing.voice_client is vc:
        return existing
    if existing is not None:
        active_streams.pop(guild_id, None)
        try:
            await existing.disconnect(force=True)
        except Exception:
            pass
    stream_client = await vc.create_stream(cls=discord.StreamClient)
    active_streams[guild_id] = stream_client
    return stream_client


def _make_slate_options(audio_target: str) -> discord.StreamOptions:
    return discord.StreamOptions(
        width=1280,
        height=720,
        fps=25,
        bitrate_kbps=STREAM_OPTIONS.bitrate_kbps,
        max_bitrate_kbps=STREAM_OPTIONS.max_bitrate_kbps,
        codec=STREAM_OPTIONS.codec,
        include_audio=STREAM_OPTIONS.include_audio,
        keyframe_interval_seconds=1.0,
        rtcp_sender_reports=STREAM_OPTIONS.rtcp_sender_reports,
        stream_preview=STREAM_OPTIONS.stream_preview,
        audio_target=audio_target,
    )


@bot.command(name='live')
async def cmd_live(ctx: commands.Context, *, target: str = '') -> None:
    if not _is_authorized(ctx):
        return
    if not ctx.guild:
        await ctx.send('Run this command inside a guild.')
        return

    audio_target, parsed_target = _parse_live_args(target)
    resolved_target = parsed_target or DEFAULT_STREAM_URL

    vc = await _ensure_voice(ctx)
    if vc is None:
        return

    slate_opts = _make_slate_options(audio_target)
    stream_client = await _ensure_stream_client(ctx.guild.id, vc)

    if not resolved_target:
        status_msg = await ctx.send('Starting standby screen: **No Live**')
        try:
            await stream_client.play_slate('No Live', subtitle='Waiting for source', spinner=False, options=slate_opts)
            await status_msg.edit(
                content=(
                    f'Go Live standby: **No Live** | Audio: `{audio_target}` | '
                    f'DAVE ready: `{stream_client.dave_ready}`\n'
                    'Send `!live <url or search query>` to switch seamlessly.'
                )
            )
        except Exception as exc:
            print(f'[LIVE] Failed to start standby slate: {exc}')
            await status_msg.edit(content='Failed to start standby screen. Check terminal logs.')
        return

    status_msg = await ctx.send(f'Loading Go Live stream (`{audio_target}`): `{resolved_target}`')
    try:
        # Show the animated spinner immediately while resolving and starting the target source.
        await stream_client.play_slate('Loading...', spinner=True, options=slate_opts)
        video_url, label, opts, via_ytdlp = await _prepare_stream(resolved_target, audio_target=audio_target)
        live_streamer_ref: dict[str, object] = {}

        async def _return_to_idle(expected: object) -> None:
            if active_streams.get(ctx.guild.id) is not stream_client:
                return
            if stream_client._streamer is not expected or not stream_client.is_connected():
                return
            try:
                await stream_client.play_slate('No Live', subtitle='Waiting for source', spinner=False, options=slate_opts)
            except Exception as idle_exc:
                print(f'[LIVE] Failed to return to No Live slate: {idle_exc}')

        def _after(error: Exception | None) -> None:
            if error:
                print(f'[LIVE] Stream ended with error: {error}')
            else:
                print('[LIVE] Stream finished.')
            expected = live_streamer_ref.get('streamer')
            if expected is not None and not bot.is_closed():
                asyncio.run_coroutine_threadsafe(_return_to_idle(expected), bot.loop)

        probe = await stream_client.play(video_url, options=opts, after=_after)
        live_streamer_ref['streamer'] = stream_client._streamer
        has_audio = probe.has_audio or bool(opts.audio_source)
        audio_state = (
            f'{audio_target} (split)' if opts.audio_source else (audio_target if has_audio else 'no audio track')
        )
        mode_label = 'yt-dlp' if via_ytdlp else 'direct'
        if probe.has_video:
            source_label = f'{probe.video_codec or "?"} {probe.width or "?"}x{probe.height or "?"}'
            fps_label = f'{probe.fps:.2f}'.rstrip('0').rstrip('.') if probe.fps else str(opts.fps)
        elif opts.audio_visualizer != 'none':
            source_label = f'audio-only ({opts.audio_visualizer} {opts.visualizer_width}x{opts.visualizer_height})'
            fps_label = str(opts.visualizer_fps)
        else:
            source_label = 'audio-only (256x144 dark)'
            fps_label = '2'
        await status_msg.edit(
            content=(
                f'Live streaming **{label}** (`{mode_label}`)\n'
                f'Source: `{source_label}` | '
                f'FPS: `{fps_label}` | Audio: `{audio_state}` | Codec: `{opts.codec}` | '
                f'DAVE ready: `{stream_client.dave_ready}`'
            )
        )
    except Exception as exc:
        print(f'[LIVE] Failed to start stream: {exc}')
        if stream_client.is_connected():
            try:
                await stream_client.play_slate('No Live', subtitle='Waiting for source', spinner=False, options=slate_opts)
            except Exception:
                pass
        await status_msg.edit(content='Failed to start live stream. Returned to No Live standby.')


@bot.command(name='cam')
async def cmd_cam(ctx: commands.Context, *, target: str = '') -> None:
    if not _is_authorized(ctx):
        return

    resolved_target = target.strip() or DEFAULT_STREAM_URL
    if not resolved_target:
        await ctx.send('Usage: `!cam <url or search query>` (or set `STREAM_URL`).')
        return

    vc = await _ensure_voice(ctx)
    if vc is None:
        return

    status_msg = await ctx.send(f'Preparing camera video: `{resolved_target}`')
    try:
        video_url, label, opts, via_ytdlp = await _prepare_stream(resolved_target)
        probe = await vc.play_video(video_url, options=opts)
        has_audio = probe.has_audio or bool(opts.audio_source)
        audio_state = 'enabled (split)' if opts.audio_source else ('enabled' if has_audio else 'no audio track')
        mode_label = 'yt-dlp' if via_ytdlp else 'direct'
        fps_label = f'{probe.fps:.2f}'.rstrip('0').rstrip('.') if probe.fps else str(opts.fps)
        await status_msg.edit(
            content=(
                f'Camera streaming **{label}** (`{mode_label}`)\n'
                f'Source: `{probe.video_codec or "?"} {probe.width or "?"}x{probe.height or "?"}` | '
                f'FPS: `{fps_label}` | Audio: `{audio_state}` | Codec: `{opts.codec}`'
            )
        )
    except Exception as exc:
        print(f'[CAM] Failed to start camera stream: {exc}')
        await status_msg.edit(content='Failed to start camera stream. Check terminal logs.')


@bot.command(name='status')
async def cmd_status(ctx: commands.Context) -> None:
    if not _is_authorized(ctx) or not ctx.guild:
        return
    stream_client = active_streams.get(ctx.guild.id)
    if stream_client is not None:
        stats = stream_client.stream_stats
        await ctx.send(f'Go Live stats:\n```\n{stats}\n```')
        return
    vc = ctx.guild.voice_client
    if isinstance(vc, discord.VideoVoiceClient) and vc.is_playing_video():
        await ctx.send(f'Camera stats:\n```\n{vc.video_stats}\n```')
        return
    await ctx.send('No active video stream.')


@bot.command(name='stop')
async def cmd_stop(ctx: commands.Context) -> None:
    if not _is_authorized(ctx) or not ctx.guild:
        return
    stream_client = active_streams.pop(ctx.guild.id, None)
    if stream_client is not None:
        await stream_client.disconnect(force=True)
    vc = ctx.guild.voice_client
    if isinstance(vc, discord.VideoVoiceClient) and vc.is_playing_video():
        vc.stop_video()
    await ctx.send('Stream stopped.')


@bot.command(name='leave')
async def cmd_leave(ctx: commands.Context) -> None:
    if not _is_authorized(ctx) or not ctx.guild:
        return
    stream_client = active_streams.pop(ctx.guild.id, None)
    if stream_client is not None:
        await stream_client.disconnect(force=True)
    vc = ctx.guild.voice_client
    if vc is not None:
        await vc.disconnect(force=True)
    await ctx.send('Disconnected.')


bot.run(TOKEN, log_handler=None)
