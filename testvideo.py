import asyncio
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse, urlsplit

# Prioritize the local forked discord.py-self checkout.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discord
from discord.ext import commands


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

DEFAULT_STREAM_URL = os.environ.get('STREAM_URL', '').strip()
WEBHOOK_URL = os.environ.get('WEBHOOK_URL', '').strip()
WEBHOOK_USERNAME = os.environ.get('WEBHOOK_USERNAME', 'Moy Remote').strip() or 'Moy Remote'
WEBHOOK_AVATAR_URL = os.environ.get('WEBHOOK_AVATAR_URL', '').strip()
COMPONENTS_V2_FLAG = 1 << 15
VOTE_TIMEOUT_SECONDS = max(5, int(os.environ.get('VOTE_TIMEOUT_SECONDS', '20') or '20'))
VOTE_MIN_VIEWERS = max(2, int(os.environ.get('VOTE_MIN_VIEWERS', '2') or '2'))
VOTE_YES_EMOJI = chr(0x2705)
VOTE_NO_EMOJI = chr(0x274C)
EMBED_COLOR_LIST = 0xFEE75C
EMBED_COLOR_INFO = 0x5865F2
EMBED_COLOR_OK = 0x57F287
EMBED_COLOR_WARN = 0x99AAB5
EMBED_COLOR_ERR = 0xED4245
DEFAULT_FOOTER = 'Respect other viewers before switching channels'
ENGINE_WATERMARK = 'Ren Engine 1.1'
DEFAULT_SLATE_FPS = 60
DEFAULT_FADE_IN_SECONDS = 0.6
# Open (non-DRM, non-Referer-gated) channels matched from the requested list and user-provided live streams.
TV_CHANNELS: dict[str, tuple[str, str]] = {
    'sctv': (
        'SCTV',
        'https://cdnjktbpid01.transvision.co.id/riutx01-1e53a0a17dec3e103432eeb8b5cdb31b/hls/U0NUVi1teQ/index.m3u8',
    ),
    'rtv': ('RTV', 'https://rtvstream.rtv.co.id:4555/hls/rtv.m3u8'),
    'tvri': ('TVRI', 'https://ott-balancer.tvri.go.id/live/eds/Nasional/hls/Nasional.m3u8'),
    'antv': (
        'antv',
        'https://janya-digimix.akamaized.net/vglive-sk-234616/indonesia/ngrp:angelindonesia_all/playlist.m3u8',
    ),
    'cnn': ('CNN Indonesia', 'https://www.youtube.com/watch?v=jWfQVN-XKSg'),
    'tvone': ('TVONE', 'https://www.youtube.com/watch?v=dzolfwJqS-E'),
    'metro': ('Metro TV', 'https://www.youtube.com/watch?v=tiIOHgDI3Ow'),
    'kompas': ('Kompas TV', 'https://www.youtube.com/watch?v=DOOrIxw5xOw'),
    'inews': ('iNews', 'https://www.youtube.com/watch?v=EvW79xg88xc'),
    'ntv': ('Nusantara TV', 'https://www.youtube.com/watch?v=nTVWUuQsXzE'),
    'cnas': ('Cartoon Network', 'https://cdn4.skygo.mn/live/disk1/Cartoon_Network/HLSv3-FTA/Cartoon_Network.m3u8'),
    'hbofamily': ('HBO Family', 'http://45.171.64.30:6060/play/a00k'),
    'nickelodeon': ('Nickelodeon', 'https://ma.anixa.tv/clips/stream/nickelodeon/playlist.php'),
}
TV_LOGOS: dict[str, str] = {
    'sctv': 'https://upload.wikimedia.org/wikipedia/commons/1/1f/Logo_SCTV.png',
    'rtv': 'https://upload.wikimedia.org/wikipedia/commons/9/93/Logo_RTV.png',
    'tvri': (
        'https://thumbor.prod.vidiocdn.com/F6W__Y0wn_7mFW0cOuz7mi7qjWU=/'
        '230x230/filters:quality(70)/vidio-web-prod-livestreaming/uploads/'
        'livestreaming/square_image/6441/528cc9.png'
    ),
    'antv': (
        'https://thumbor.prod.vidiocdn.com/IRVkD3QGRzroJ4IZzXBpS-0MRls=/'
        '230x230/filters:quality(70)/vidio-web-prod-livestreaming/uploads/'
        'livestreaming/square_image/782/e1af8b.png'
    ),
    'cnn': 'https://i.imgur.com/o0DSsY1.png',
    'tvone': (
        'https://thumbor.prod.vidiocdn.com/APQ6a9vXvN6lU1zjeyL15IV_AJQ=/'
        '230x230/filters:quality(70)/vidio-web-prod-livestreaming/uploads/'
        'livestreaming/square_image/783/07750c.png'
    ),
    'metro': (
        'https://thumbor.prod.vidiocdn.com/u0aa_S_rQeujrp5eR6LwXdertrI=/'
        '230x230/filters:quality(70)/vidio-web-prod-livestreaming/uploads/'
        'livestreaming/square_image/777/ea8483.png'
    ),
    'kompas': (
        'https://thumbor.prod.vidiocdn.com/Pf8yLSfHEUZeRI9tUzLDR2U8Zow=/'
        '230x230/filters:quality(70)/vidio-web-prod-livestreaming/uploads/'
        'livestreaming/square_image/874/042ca3.png'
    ),
    'inews': (
        'https://thumbor.prod.vidiocdn.com/wSfbef0k6V3fn7rnZa4azgVrLcM=/'
        '230x230/filters:quality(70)/vidio-web-prod-livestreaming/uploads/'
        'livestreaming/square_image/728/eb7747.png'
    ),
    'ntv': (
        'https://thumbor.prod.vidiocdn.com/npPL9VlWMJ5owmeupR7ucPjdGl4=/'
        '230x230/filters:quality(70)/vidio-web-prod-livestreaming/uploads/'
        'livestreaming/square_image/7432/bfecbc.png'
    ),
    'cnas': (
        'https://upload.wikimedia.org/wikipedia/commons/thumb/8/80/'
        'Cartoon_Network_2010_logo.svg/960px-Cartoon_Network_2010_logo.svg.png'
    ),
    'hbofamily': (
        'https://images.indihometv.com/images/channels/'
        'imageCir_HBO-Familly-180x180_2025_11_05_11_14_46.jpg'
    ),
    'nickelodeon': (
        'https://www.citypng.com/public/uploads/preview/'
        'hd-nickelodeon-nick-splash-logo-icon-png-701751694710415awui6lgjdm.png?v=2025061816'
    ),
}
DEFAULT_AUDIO_TARGET = os.environ.get('AUDIO_TARGET', 'stream').strip().lower() or 'stream'
DEFAULT_RTCP_SR = os.environ.get('RTCP_SR', '1').strip().lower() not in ('0', 'false', 'no')
DEFAULT_STREAM_PREVIEW = os.environ.get('STREAM_PREVIEW', '1').strip().lower() not in ('0', 'false', 'no')
DEFAULT_HW_ACCEL = os.environ.get('HW_ACCEL', '1').strip().lower() not in ('0', 'false', 'no')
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
    'bilibili.tv',
    'bstation.tv',
    'drive.google.com',
    'drive.usercontent.google.com',
)
DIRECT_MEDIA_EXTS = ('.m3u8', '.m3u', '.mpd', '.ts', '.mp4', '.mkv', '.webm', '.mov', '.flv', '.avi', '.mp3', '.aac')
SUBTITLE_EXTS = ('.srt', '.vtt', '.ass', '.ssa')
MAX_SUBTITLE_BYTES = 5 * 1024 * 1024
VIDEO_PRESETS: dict[str, tuple[int, int, int, int, int]] = {
    'sd': (854, 480, 30, 1000, 1800),
    'hd': (1280, 720, 30, 2000, 3200),
}
GDRIVE_ID_RE = re.compile(r'/file/d/([A-Za-z0-9_-]{10,})')


@dataclass
class LiveCommandArgs:
    audio_target: str | None = None
    target: str = ''
    width: int | None = None
    height: int | None = None
    fps: int | None = None
    title: str | None = None
    subtitle: str | None = None
    aspect_ratio: str | None = None
    preset: str | None = None
    has_flags: bool = False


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
    hardware_acceleration=DEFAULT_HW_ACCEL,
    include_audio=True,
    keyframe_interval_seconds=1.5,
    rtcp_sender_reports=DEFAULT_RTCP_SR,
    stream_preview=DEFAULT_STREAM_PREVIEW,
    user_agent=DEFAULT_USER_AGENT,
    match_source=True,
    live_start_index=-2,
    single_process_av=True,
    audio_target=DEFAULT_AUDIO_TARGET,
    audio_visualizer=DEFAULT_AUDIO_VISUALIZER,
    encoder_preset='superfast',
    video_profile='main',
    auto_bitrate=True,
)

bot = commands.Bot(
    command_prefix='!',
    self_bot=False,
    user_bot=True,
    help_command=None,
)
active_streams: dict[int, discord.StreamClient] = {}
active_sessions: dict[int, dict[str, object]] = {}
pinned_voice: dict[int, dict[str, object]] = {}
active_votes: dict[int, dict[str, object]] = {}


def _is_human_caller(ctx: commands.Context) -> bool:
    return not ctx.author.bot and ctx.webhook_id is None


def _is_owner(ctx: commands.Context) -> bool:
    if not _is_human_caller(ctx):
        return False
    if bot.user and ctx.author.id == bot.user.id:
        return True
    if ALLOWED_OWNER_ID is not None and ctx.author.id == ALLOWED_OWNER_ID:
        return True
    return False


def _vc_human_viewers(channel: object) -> list[discord.Member]:
    members = getattr(channel, 'members', ())
    bot_id = bot.user.id if bot.user else None
    return [m for m in members if not getattr(m, 'bot', False) and m.id != bot_id]


def _is_bot_playing_media(guild: discord.Guild) -> bool:
    sc = active_streams.get(guild.id)
    if sc is not None and sc.is_playing() and guild.id in active_sessions:
        return True
    vc = guild.voice_client
    return isinstance(vc, discord.VideoVoiceClient) and vc.is_playing_video()


def _webhook_base_url() -> str:
    if not WEBHOOK_URL:
        return ''
    parts = urlsplit(WEBHOOK_URL)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        return ''
    return f'{parts.scheme}://{parts.netloc}{parts.path.rstrip("/")}'


def _build_components_v2(
    *,
    mention_id: int | None = None,
    title: str | None = None,
    description: str | None = None,
    color: int = EMBED_COLOR_INFO,
    footer: str | None = None,
    thumbnail_url: str | None = None,
) -> list[dict[str, object]]:
    body_parts: list[str] = []
    if title:
        body_parts.append(f'### {title[:200]}')
    if description:
        body_parts.append(description[:3600])
    body_text = '\n'.join(body_parts).strip() or ' '

    container_items: list[dict[str, object]] = []
    if thumbnail_url:
        container_items.append(
            {
                'type': 9,
                'accessory': {
                    'type': 11,
                    'media': {'url': thumbnail_url},
                },
                'components': [{'type': 10, 'content': body_text}],
            }
        )
    else:
        container_items.append({'type': 10, 'content': body_text})

    if footer:
        container_items.append({'type': 14, 'divider': True, 'spacing': 1})
        container_items.append({'type': 10, 'content': f'-# {footer[:300]}'})

    components: list[dict[str, object]] = []
    if mention_id is not None:
        components.append({'type': 10, 'content': f'<@{mention_id}>'})
    components.append(
        {
            'type': 17,
            'accent_color': color,
            'components': container_items,
        }
    )
    return components


def _webhook_request_sync(method: str, url: str, payload: dict[str, object]) -> dict[str, object] | None:
    body = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            'Content-Type': 'application/json',
            'User-Agent': 'DiscordBot (https://discord.com, 1.0)',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode('utf-8', 'replace')
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode('utf-8', 'replace')[:200]
        print(f'[WEBHOOK] {method} request failed: HTTP {exc.code} {err_body}')
        return None
    except Exception as exc:
        print(f'[WEBHOOK] {method} request failed: {type(exc).__name__}')
        return None


class _ControlMessage:
    def __init__(
        self,
        *,
        mention_id: int,
        webhook_msg_id: str | None = None,
        webhook_channel_id: int | None = None,
        fallback_msg: discord.Message | None = None,
    ) -> None:
        self._mention_id = mention_id
        self._webhook_msg_id = webhook_msg_id
        self._webhook_channel_id = webhook_channel_id
        self._fallback_msg = fallback_msg

    @property
    def message_id(self) -> int | None:
        if self._webhook_msg_id and self._webhook_msg_id.isdigit():
            return int(self._webhook_msg_id)
        if self._fallback_msg is not None:
            return self._fallback_msg.id
        return None

    async def fetch_discord_message(self, fallback_channel: object) -> discord.Message | None:
        if self._fallback_msg is not None:
            return self._fallback_msg
        if not self._webhook_msg_id or not self._webhook_msg_id.isdigit():
            return None
        target_ch = None
        if self._webhook_channel_id is not None:
            target_ch = bot.get_channel(self._webhook_channel_id)
            if target_ch is None:
                try:
                    target_ch = await bot.fetch_channel(self._webhook_channel_id)
                except Exception:
                    target_ch = None
        if target_ch is None:
            target_ch = fallback_channel
        if target_ch is not None and hasattr(target_ch, 'fetch_message'):
            try:
                return await target_ch.fetch_message(int(self._webhook_msg_id))
            except Exception as exc:
                print(f'[VOTE] Could not fetch message for reactions: {type(exc).__name__}')
        return None

    async def edit(
        self,
        *,
        title: str | None = None,
        description: str | None = None,
        color: int = EMBED_COLOR_INFO,
        footer: str | None = None,
        thumbnail_url: str | None = None,
    ) -> None:
        mention = f'<@{self._mention_id}>'
        base = _webhook_base_url()
        if base and self._webhook_msg_id:
            payload: dict[str, object] = {
                'flags': COMPONENTS_V2_FLAG,
                'allowed_mentions': {'users': [str(self._mention_id)]},
                'components': _build_components_v2(
                    mention_id=self._mention_id,
                    title=title,
                    description=description,
                    color=color,
                    footer=footer,
                    thumbnail_url=thumbnail_url,
                ),
            }
            url = f'{base}/messages/{self._webhook_msg_id}?with_components=true'
            res = await asyncio.to_thread(_webhook_request_sync, 'PATCH', url, payload)
            if res is not None:
                return
        if self._fallback_msg is not None:
            text_parts = [mention]
            if title:
                text_parts.append(f'**{title}**')
            if description:
                text_parts.append(description)
            if footer:
                text_parts.append(f'-# {footer}')
            await self._fallback_msg.edit(content='\n'.join(text_parts)[:2000])


async def _send_control(
    ctx: commands.Context,
    *,
    title: str | None = None,
    description: str | None = None,
    color: int = EMBED_COLOR_INFO,
    footer: str | None = None,
    thumbnail_url: str | None = None,
) -> _ControlMessage:
    mention_id = ctx.author.id
    mention = f'<@{mention_id}>'
    base = _webhook_base_url()
    if base:
        payload: dict[str, object] = {
            'flags': COMPONENTS_V2_FLAG,
            'username': WEBHOOK_USERNAME,
            'allowed_mentions': {'users': [str(mention_id)]},
            'components': _build_components_v2(
                mention_id=mention_id,
                title=title,
                description=description,
                color=color,
                footer=footer,
                thumbnail_url=thumbnail_url,
            ),
        }
        if WEBHOOK_AVATAR_URL:
            payload['avatar_url'] = WEBHOOK_AVATAR_URL
        url = f'{base}?wait=true&with_components=true'
        res = await asyncio.to_thread(_webhook_request_sync, 'POST', url, payload)
        if isinstance(res, dict) and res.get('id'):
            ch_raw = res.get('channel_id')
            ch_id = int(ch_raw) if isinstance(ch_raw, (str, int)) and str(ch_raw).isdigit() else None
            return _ControlMessage(
                mention_id=mention_id,
                webhook_msg_id=str(res['id']),
                webhook_channel_id=ch_id,
            )

    text_parts = [mention]
    if title:
        text_parts.append(f'**{title}**')
    if description:
        text_parts.append(description)
    if footer:
        text_parts.append(f'-# {footer}')
    msg = await ctx.send('\n'.join(text_parts)[:2000])
    return _ControlMessage(mention_id=mention_id, fallback_msg=msg)


def _default_audio_target(target: str) -> str:
    return 'mic' if _resolve_tv_channel(target) is not None else STREAM_OPTIONS.audio_target


def _format_audio_label(audio_target: str, has_audio: bool = True) -> str:
    if not has_audio:
        return 'No Audio'
    return 'Mic' if audio_target == 'mic' else 'Stream'


def _make_stream_after(
    guild: discord.Guild,
    stream_client: discord.StreamClient,
    live_streamer_ref: dict[str, object],
    slate_opts: discord.StreamOptions,
):
    async def _return_to_idle(expected: object) -> None:
        if active_streams.get(guild.id) is not stream_client:
            return
        if stream_client._streamer is not expected or not stream_client.is_connected():
            return
        ended_sess = active_sessions.pop(guild.id, None)
        if ended_sess:
            _cleanup_temp_file(ended_sess.get('sub_path'))  # type: ignore[arg-type]
        pin = pinned_voice.get(guild.id)
        if pin is not None and pin.get('resume_live'):
            pin['was_standby'] = True
        try:
            await stream_client.play_slate(
                'No Live',
                subtitle='Waiting for source',
                spinner=False,
                fps=DEFAULT_SLATE_FPS,
                watermark=ENGINE_WATERMARK,
                options=slate_opts,
            )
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

    return _after


async def _run_change_vote(
    ctx: commands.Context,
    *,
    viewers: list[discord.Member],
    action_text: str,
    thumbnail_url: str | None = None,
) -> _ControlMessage | None:
    guild = ctx.guild
    if guild is None:
        return None
    if guild.id in active_votes:
        await _send_control(
            ctx,
            title='Vote In Progress',
            description='Please wait for the current vote to finish.',
            color=EMBED_COLOR_WARN,
        )
        return None

    viewer_ids = {m.id for m in viewers}
    yes_ids: set[int] = {ctx.author.id} if ctx.author.id in viewer_ids else set()
    no_ids: set[int] = set()
    required = (len(viewer_ids) // 2) + 1
    no_limit = (len(viewer_ids) - required) + 1
    changed = asyncio.Event()

    def _vote_body(remaining_s: int) -> str:
        return (
            f'**{ctx.author.display_name}** wants to **{action_text}**\n'
            f'React {VOTE_YES_EMOJI} to agree or {VOTE_NO_EMOJI} to decline.\n'
            f'Votes: **{len(yes_ids)} / {required}** agree | **{len(no_ids)}** decline\n'
            f'Time left: **{max(0, remaining_s)}s**'
        )

    vote_msg_ctrl = await _send_control(
        ctx,
        title='Vote to Change',
        description=_vote_body(VOTE_TIMEOUT_SECONDS),
        color=EMBED_COLOR_LIST,
        footer=DEFAULT_FOOTER,
        thumbnail_url=thumbnail_url,
    )
    msg_id = vote_msg_ctrl.message_id
    if msg_id is None:
        return None

    vote_state: dict[str, object] = {
        'message_id': msg_id,
        'viewer_ids': viewer_ids,
        'yes_ids': yes_ids,
        'no_ids': no_ids,
        'changed': changed,
    }
    active_votes[guild.id] = vote_state

    try:
        discord_msg = await vote_msg_ctrl.fetch_discord_message(ctx.channel)
        if discord_msg is not None:
            for emoji in (VOTE_YES_EMOJI, VOTE_NO_EMOJI):
                try:
                    await discord_msg.add_reaction(emoji)
                except Exception as exc:
                    print(f'[VOTE] Failed to add reaction: {type(exc).__name__}')

        deadline = time.monotonic() + VOTE_TIMEOUT_SECONDS
        last_edit = time.monotonic()
        while True:
            if len(yes_ids) >= required:
                await vote_msg_ctrl.edit(
                    title='Vote Passed',
                    description=f'Switching: **{action_text}**',
                    color=EMBED_COLOR_OK,
                    footer=DEFAULT_FOOTER,
                    thumbnail_url=thumbnail_url,
                )
                return vote_msg_ctrl
            if len(no_ids) >= no_limit:
                await vote_msg_ctrl.edit(
                    title='Vote Declined',
                    description=f'Keeping the current stream ({len(yes_ids)} / {required} agreed).',
                    color=EMBED_COLOR_ERR,
                    footer=DEFAULT_FOOTER,
                    thumbnail_url=thumbnail_url,
                )
                return None

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await vote_msg_ctrl.edit(
                    title='Vote Timed Out',
                    description=f'Not enough votes ({len(yes_ids)} / {required}). Keeping the current stream.',
                    color=EMBED_COLOR_WARN,
                    footer=DEFAULT_FOOTER,
                    thumbnail_url=thumbnail_url,
                )
                return None

            try:
                await asyncio.wait_for(changed.wait(), timeout=min(5.0, remaining))
                changed.clear()
                should_edit = True
            except asyncio.TimeoutError:
                should_edit = (time.monotonic() - last_edit) >= 4.5

            if should_edit:
                rem_after = max(0, int(round(deadline - time.monotonic())))
                if rem_after > 0 and len(yes_ids) < required and len(no_ids) < no_limit:
                    await vote_msg_ctrl.edit(
                        title='Vote to Change',
                        description=_vote_body(rem_after),
                        color=EMBED_COLOR_LIST,
                        footer=DEFAULT_FOOTER,
                        thumbnail_url=thumbnail_url,
                    )
                    last_edit = time.monotonic()
    finally:
        active_votes.pop(guild.id, None)


def _handle_vote_reaction(payload: discord.RawReactionActionEvent, *, added: bool) -> None:
    guild_id = payload.guild_id
    if guild_id is None:
        return
    vote = active_votes.get(guild_id)
    if vote is None or payload.message_id != vote.get('message_id'):
        return
    viewer_ids = vote.get('viewer_ids')
    if not isinstance(viewer_ids, set) or payload.user_id not in viewer_ids:
        return
    emoji_str = str(payload.emoji)
    yes_ids = vote['yes_ids']
    no_ids = vote['no_ids']
    changed = vote['changed']
    assert isinstance(yes_ids, set) and isinstance(no_ids, set) and isinstance(changed, asyncio.Event)
    if emoji_str == VOTE_YES_EMOJI:
        if added:
            no_ids.discard(payload.user_id)
            yes_ids.add(payload.user_id)
        else:
            yes_ids.discard(payload.user_id)
        changed.set()
    elif emoji_str == VOTE_NO_EMOJI:
        if added:
            yes_ids.discard(payload.user_id)
            no_ids.add(payload.user_id)
        else:
            no_ids.discard(payload.user_id)
        changed.set()


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent) -> None:
    _handle_vote_reaction(payload, added=True)


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent) -> None:
    _handle_vote_reaction(payload, added=False)


def _get_tv_logo(target: str) -> str | None:
    return TV_LOGOS.get(target.strip().lower())


def _set_voice_pin(
    guild_id: int,
    channel_id: int,
    owner_id: int,
    *,
    resume_live: bool = False,
    was_standby: bool = False,
    audio_target: str | None = None,
) -> None:
    existing = pinned_voice.get(guild_id)
    if existing is None:
        pinned_voice[guild_id] = {
            'channel_id': channel_id,
            'owner_id': owner_id,
            'resume_live': resume_live,
            'was_standby': was_standby,
            'audio_target': audio_target or STREAM_OPTIONS.audio_target,
            'recovering': False,
            'last_attempt_mono': 0.0,
        }
        return
    existing['channel_id'] = channel_id
    existing['owner_id'] = owner_id
    existing['resume_live'] = resume_live
    existing['was_standby'] = was_standby
    if audio_target is not None:
        existing['audio_target'] = audio_target


def _resolve_tv_channel(target: str) -> tuple[str, str] | None:
    key = target.strip().lower()
    entry = TV_CHANNELS.get(key)
    if entry is None:
        return None
    label, url = entry
    return url, label


def _normalize_gdrive_url(url: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or '').lower()
    if host not in ('drive.google.com', 'drive.usercontent.google.com'):
        return url
    file_id: str | None = None
    qs = parse_qs(parsed.query)
    if 'id' in qs and qs['id']:
        file_id = qs['id'][0].strip()
    else:
        match = GDRIVE_ID_RE.search(parsed.path)
        if match:
            file_id = match.group(1)
    if file_id:
        return f'https://drive.google.com/file/d/{file_id}/view'
    return url


def _is_gdrive_url(url: str) -> bool:
    host = (urlparse(url.strip()).hostname or '').lower()
    return host in ('drive.google.com', 'drive.usercontent.google.com')


def _is_youtube_url(url: str) -> bool:
    stripped = url.strip().lower()
    if stripped.startswith(('ytsearch:', 'ytsearch1:')):
        return True
    host = (urlparse(stripped).hostname or '').lower()
    yt_hosts = ('youtube.com', 'youtu.be', 'music.youtube.com')
    return any(host == suffix or host.endswith('.' + suffix) for suffix in yt_hosts)


def _should_use_ytdlp(target: str) -> bool:
    stripped = target.strip()
    if stripped.lower().startswith(('ytsearch:', 'ytsearch1:', 'scsearch:')):
        return True
    parsed = urlparse(stripped)
    if parsed.scheme not in ('http', 'https'):
        return not os.path.exists(stripped)
    host = (parsed.hostname or '').lower()
    if host in ('drive.google.com', 'drive.usercontent.google.com'):
        return True
    path_lower = parsed.path.lower()
    if path_lower.endswith(DIRECT_MEDIA_EXTS):
        return False
    return any(host == suffix or host.endswith('.' + suffix) for suffix in YTDLP_HOST_SUFFIXES)


def _resolve_with_ytdlp_sync(target: str, *, max_height: int = 720) -> dict[str, object]:
    query = _normalize_gdrive_url(target.strip())
    parsed = urlparse(query)
    if parsed.scheme not in ('http', 'https') and not query.lower().startswith(('ytsearch:', 'ytsearch1:')):
        query = f'ytsearch1:{query}'

    safe_h = max(144, int(max_height))
    if _is_gdrive_url(query):
        # Prefer muxed MP4+AAC on Google Drive so playback uses a single FFmpeg process.
        fmt = (
            f'best[vcodec^=avc1][acodec!=none][height<={safe_h}]/'
            f'bestvideo[vcodec^=avc1][height<={safe_h}]+bestaudio/'
            f'best[height<={safe_h}]/best'
        )
    elif _is_youtube_url(query):
        # Prefer HLS (m3u8) on YouTube to avoid flaky 403 errors from direct HTTPS DASH URLs.
        fmt = (
            f'bestvideo[vcodec^=avc1][protocol*=m3u8][height<={safe_h}]+bestaudio[protocol*=m3u8]/'
            f'bestvideo[protocol*=m3u8][height<={safe_h}]+bestaudio[protocol*=m3u8]/'
            f'best[protocol*=m3u8][height<={safe_h}]/'
            f'bestvideo[vcodec^=avc1][height<={safe_h}]+bestaudio/'
            f'best[vcodec^=avc1][height<={safe_h}]/best[height<={safe_h}]/best'
        )
    else:
        fmt = (
            f'bestvideo[vcodec^=avc1][height<={safe_h}]+bestaudio/'
            f'best[vcodec^=avc1][height<={safe_h}]/best[height<={safe_h}]/best'
        )

    cmd = [
        YTDLP_BIN,
        '--no-playlist',
        '--no-warnings',
        '-f',
        fmt,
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
            has_audio_fmt = (
                acodec != 'none'
                or fmt.get('audio_ext') not in (None, 'none')
                or str(fmt.get('resolution') or '').lower() == 'audio only'
            )
            if vcodec != 'none' and not video_url:
                video_url = fmt_url
                if fmt.get('fps'):
                    fps = fmt.get('fps')
            elif vcodec == 'none' and has_audio_fmt and not audio_url:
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


def _parse_resolution(raw: str) -> tuple[int, int]:
    val = raw.strip().lower().rstrip('p')
    if 'x' in val:
        w_s, h_s = val.split('x', 1)
        w = int(w_s)
        h = int(h_s)
    else:
        h = int(val)
        w = int(round(h * 16 / 9))
    w = max(160, w - (w % 2))
    h = max(120, h - (h % 2))
    return w, h


def _parse_live_args(raw: str) -> LiveCommandArgs:
    result = LiveCommandArgs()
    stripped = raw.strip()
    if not stripped:
        return result

    try:
        tokens = shlex.split(stripped)
    except ValueError:
        tokens = stripped.split()

    target_parts: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == '--mic':
            result.audio_target = 'mic'
            result.has_flags = True
        elif tok == '--stream':
            result.audio_target = 'stream'
            result.has_flags = True
        elif tok.startswith('--r='):
            result.width, result.height = _parse_resolution(tok[4:])
            result.has_flags = True
        elif tok == '--r' and idx + 1 < len(tokens):
            idx += 1
            result.width, result.height = _parse_resolution(tokens[idx])
            result.has_flags = True
        elif tok.startswith('--f='):
            result.fps = max(1, min(60, int(tok[4:])))
            result.has_flags = True
        elif tok == '--f' and idx + 1 < len(tokens):
            idx += 1
            result.fps = max(1, min(60, int(tokens[idx])))
            result.has_flags = True
        elif tok.startswith('--t='):
            result.title = tok[4:].strip()
            result.has_flags = True
        elif tok == '--t' and idx + 1 < len(tokens):
            idx += 1
            result.title = tokens[idx].strip()
            result.has_flags = True
        elif tok.startswith('--st='):
            result.subtitle = tok[5:].strip()
            result.has_flags = True
        elif tok == '--st' and idx + 1 < len(tokens):
            idx += 1
            result.subtitle = tokens[idx].strip()
            result.has_flags = True
        elif tok.startswith('--ar='):
            result.aspect_ratio = tok[5:].strip()
            result.has_flags = True
        elif tok == '--ar' and idx + 1 < len(tokens):
            idx += 1
            result.aspect_ratio = tokens[idx].strip()
            result.has_flags = True
        elif tok.startswith('--p='):
            result.preset = tok[4:].strip().lower()
            result.has_flags = True
        elif tok == '--p' and idx + 1 < len(tokens):
            idx += 1
            result.preset = tokens[idx].strip().lower()
            result.has_flags = True
        else:
            target_parts.append(tok)
        idx += 1

    if result.preset is not None and result.preset not in VIDEO_PRESETS:
        raise ValueError(f'Unknown preset {result.preset!r}; expected SD or HD.')
    result.target = ' '.join(target_parts).strip()
    return result


def _merge_live_args(prev: LiveCommandArgs, override: LiveCommandArgs) -> LiveCommandArgs:
    width = override.width if override.width is not None else prev.width
    height = override.height if override.height is not None else prev.height
    fps = override.fps if override.fps is not None else prev.fps
    if override.preset is not None and override.width is None and override.height is None:
        width, height = None, None
    if override.preset is not None and override.fps is None:
        fps = None
    return LiveCommandArgs(
        audio_target=override.audio_target if override.audio_target is not None else prev.audio_target,
        target=prev.target,
        width=width,
        height=height,
        fps=fps,
        title=override.title if override.title is not None else prev.title,
        subtitle=override.subtitle if override.subtitle is not None else prev.subtitle,
        aspect_ratio=override.aspect_ratio if override.aspect_ratio is not None else prev.aspect_ratio,
        preset=override.preset if override.preset is not None else prev.preset,
        has_flags=True,
    )


def _download_subtitle_sync(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in ('http', 'https'):
        raise ValueError('Subtitle link must start with http:// or https://')
    ext = os.path.splitext(parsed.path)[1].lower()
    if ext not in SUBTITLE_EXTS:
        ext = '.srt'
    req = urllib.request.Request(url.strip(), headers={'User-Agent': DEFAULT_USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = resp.read(MAX_SUBTITLE_BYTES + 1)
    if len(data) > MAX_SUBTITLE_BYTES:
        raise ValueError('Subtitle file exceeds 5 MB limit.')
    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as handle:
        handle.write(data)
        return handle.name


async def _fetch_subtitle(ctx: commands.Context, subtitle_arg: str | None) -> str | None:
    if not subtitle_arg:
        return None
    if subtitle_arg.lower() == 'this':
        attachments = list(ctx.message.attachments)
        if not attachments:
            raise ValueError('No subtitle file attached to this message.')
        picked = next(
            (att for att in attachments if att.filename.lower().endswith(SUBTITLE_EXTS)),
            attachments[0],
        )
        ext = os.path.splitext(picked.filename)[1].lower()
        if ext not in SUBTITLE_EXTS:
            ext = '.srt'
        raw = await picked.read()
        if len(raw) > MAX_SUBTITLE_BYTES:
            raise ValueError('Attached subtitle exceeds 5 MB limit.')
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as handle:
            handle.write(raw)
            return handle.name
    return await asyncio.to_thread(_download_subtitle_sync, subtitle_arg)


def _cleanup_temp_file(path: str | None) -> None:
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


async def _prepare_stream(
    target: str,
    *,
    parsed_args: LiveCommandArgs,
    subtitle_path: str | None = None,
    start_time_seconds: float | None = None,
    cached_resolved: dict[str, object] | None = None,
) -> tuple[str, str, discord.StreamOptions, bool, dict[str, object] | None]:
    width = STREAM_OPTIONS.width
    height = STREAM_OPTIONS.height
    fps = STREAM_OPTIONS.fps
    bitrate = STREAM_OPTIONS.bitrate_kbps
    max_bitrate = STREAM_OPTIONS.max_bitrate_kbps

    if parsed_args.preset is not None:
        width, height, fps, bitrate, max_bitrate = VIDEO_PRESETS[parsed_args.preset]
    if parsed_args.width is not None and parsed_args.height is not None:
        width, height = parsed_args.width, parsed_args.height
        if parsed_args.preset is None:
            if height <= 480:
                bitrate, max_bitrate = 1000, 1600
            elif height <= 720:
                bitrate, max_bitrate = 1800, 3000
    if parsed_args.fps is not None:
        fps = parsed_args.fps

    audio_target = parsed_args.audio_target or _default_audio_target(target)
    explicit_resize = parsed_args.preset is not None or parsed_args.height is not None or parsed_args.fps is not None
    match_source = (parsed_args.aspect_ratio is None) and (not explicit_resize or STREAM_OPTIONS.match_source)

    tv_label_override: str | None = None
    tv_match = _resolve_tv_channel(target)
    if tv_match is not None:
        tv_url, tv_label = tv_match
        if not _should_use_ytdlp(tv_url):
            opts = discord.StreamOptions(
                width=width,
                height=height,
                fps=fps,
                bitrate_kbps=bitrate,
                max_bitrate_kbps=max_bitrate,
                codec=STREAM_OPTIONS.codec,
                hardware_acceleration=STREAM_OPTIONS.hardware_acceleration,
                include_audio=STREAM_OPTIONS.include_audio,
                keyframe_interval_seconds=STREAM_OPTIONS.keyframe_interval_seconds,
                rtcp_sender_reports=STREAM_OPTIONS.rtcp_sender_reports,
                stream_preview=STREAM_OPTIONS.stream_preview,
                user_agent=STREAM_OPTIONS.user_agent,
                match_source=match_source,
                live_start_index=STREAM_OPTIONS.live_start_index,
                single_process_av=STREAM_OPTIONS.single_process_av,
                audio_target=audio_target,
                audio_visualizer=STREAM_OPTIONS.audio_visualizer,
                aspect_ratio=parsed_args.aspect_ratio,
                subtitle_path=subtitle_path,
                start_time_seconds=None,
                fade_in_seconds=DEFAULT_FADE_IN_SECONDS,
                encoder_preset=STREAM_OPTIONS.encoder_preset,
                video_profile=STREAM_OPTIONS.video_profile,
                auto_bitrate=parsed_args.preset is None,
            )
            return tv_url, parsed_args.title or tv_label, opts, False, {'is_live': True}
        target = tv_url
        tv_label_override = tv_label

    if not _should_use_ytdlp(target):
        opts = discord.StreamOptions(
            width=width,
            height=height,
            fps=fps,
            bitrate_kbps=bitrate,
            max_bitrate_kbps=max_bitrate,
            codec=STREAM_OPTIONS.codec,
            hardware_acceleration=STREAM_OPTIONS.hardware_acceleration,
            include_audio=STREAM_OPTIONS.include_audio,
            keyframe_interval_seconds=STREAM_OPTIONS.keyframe_interval_seconds,
            rtcp_sender_reports=STREAM_OPTIONS.rtcp_sender_reports,
            stream_preview=STREAM_OPTIONS.stream_preview,
            user_agent=STREAM_OPTIONS.user_agent,
            match_source=match_source,
            live_start_index=STREAM_OPTIONS.live_start_index,
            single_process_av=STREAM_OPTIONS.single_process_av,
            audio_target=audio_target,
            audio_visualizer=STREAM_OPTIONS.audio_visualizer,
            aspect_ratio=parsed_args.aspect_ratio,
            subtitle_path=subtitle_path,
            start_time_seconds=start_time_seconds,
            fade_in_seconds=0.0 if start_time_seconds else DEFAULT_FADE_IN_SECONDS,
            encoder_preset=STREAM_OPTIONS.encoder_preset,
            video_profile=STREAM_OPTIONS.video_profile,
            auto_bitrate=parsed_args.preset is None,
        )
        return target, parsed_args.title or target, opts, False, None

    cached_max_h = int(cached_resolved.get('max_height', 0)) if cached_resolved else 0
    if cached_resolved is not None and height <= cached_max_h:
        resolved = cached_resolved
    else:
        resolved = await asyncio.to_thread(_resolve_with_ytdlp_sync, target, max_height=height)
        resolved['max_height'] = height

    opts = discord.StreamOptions(
        width=width,
        height=height,
        fps=fps,
        bitrate_kbps=bitrate,
        max_bitrate_kbps=max_bitrate,
        codec=STREAM_OPTIONS.codec,
        hardware_acceleration=STREAM_OPTIONS.hardware_acceleration,
        include_audio=True,
        keyframe_interval_seconds=STREAM_OPTIONS.keyframe_interval_seconds,
        rtcp_sender_reports=STREAM_OPTIONS.rtcp_sender_reports,
        stream_preview=STREAM_OPTIONS.stream_preview,
        user_agent=str(resolved['user_agent']),
        audio_source=str(resolved['audio_url']) if resolved.get('audio_url') else None,
        match_source=match_source,
        live_start_index=STREAM_OPTIONS.live_start_index if resolved.get('is_live') else None,
        single_process_av=STREAM_OPTIONS.single_process_av,
        audio_target=audio_target,
        audio_visualizer=STREAM_OPTIONS.audio_visualizer,
        aspect_ratio=parsed_args.aspect_ratio,
        subtitle_path=subtitle_path,
        start_time_seconds=None if resolved.get('is_live') else start_time_seconds,
        allow_playlist_seek=not bool(resolved.get('is_live')),
        fade_in_seconds=0.0 if (start_time_seconds and not resolved.get('is_live')) else DEFAULT_FADE_IN_SECONDS,
        encoder_preset=STREAM_OPTIONS.encoder_preset,
        video_profile=STREAM_OPTIONS.video_profile,
        auto_bitrate=parsed_args.preset is None,
    )
    resolved_title = parsed_args.title or tv_label_override or str(resolved['title'])
    return str(resolved['video_url']), resolved_title, opts, True, resolved


async def _ensure_voice(ctx: commands.Context) -> discord.VideoVoiceClient | None:
    if not ctx.author.voice or not ctx.author.voice.channel:
        await _send_control(ctx, title='Voice Required', description='Join a voice channel first.', color=EMBED_COLOR_ERR)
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
    from discord.video_player import _detect_hardware_h264_encoder

    hw_enc = _detect_hardware_h264_encoder() if STREAM_OPTIONS.hardware_acceleration else None
    enc_label = f'{hw_enc} (auto)' if hw_enc else f'libx264 ({STREAM_OPTIONS.encoder_preset}/{STREAM_OPTIONS.video_profile})'
    print(f'Ready as {bot.user} ({bot.user.id if bot.user else "?"})')
    print(
        f'Config: encoder={enc_label} | auto_bitrate={STREAM_OPTIONS.auto_bitrate} | '
        f'RTCP_SR={STREAM_OPTIONS.rtcp_sender_reports} | preview={STREAM_OPTIONS.stream_preview} | '
        f'visualizer={STREAM_OPTIONS.audio_visualizer}'
    )
    if DEFAULT_STREAM_URL:
        print(f'Default stream URL: {DEFAULT_STREAM_URL}')
    print(f'Webhook remote: {"enabled" if _webhook_base_url() else "disabled (set WEBHOOK_URL)"}')
    print(f'TV channels loaded: {len(TV_CHANNELS)}')
    print('Commands: !list | !help | !join | !live | !cam | !status | !stop | !leave')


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
        fps=DEFAULT_SLATE_FPS,
        bitrate_kbps=STREAM_OPTIONS.bitrate_kbps,
        max_bitrate_kbps=STREAM_OPTIONS.max_bitrate_kbps,
        codec=STREAM_OPTIONS.codec,
        include_audio=STREAM_OPTIONS.include_audio,
        keyframe_interval_seconds=1.0,
        rtcp_sender_reports=STREAM_OPTIONS.rtcp_sender_reports,
        stream_preview=STREAM_OPTIONS.stream_preview,
        audio_target=audio_target,
    )


@bot.command(name='list', aliases=['channels', 'tv'])
async def cmd_list(ctx: commands.Context) -> None:
    if not _is_human_caller(ctx):
        return
    tv_lines = [f'`{code}`  {label}' for code, (label, _url) in TV_CHANNELS.items()]
    description = '\n'.join(tv_lines) + '\n\nType `!<channel>` or `!live <channel>` to watch.'
    await _send_control(
        ctx,
        title='TV Channels',
        description=description,
        color=EMBED_COLOR_LIST,
        footer=DEFAULT_FOOTER,
    )


@bot.command(name='help', aliases=['commands'])
async def cmd_help(ctx: commands.Context) -> None:
    if not _is_human_caller(ctx):
        return
    bot_name = bot.user.display_name if bot.user else 'Bot'
    ctrl_lines = [
        '`!list` : Show TV channels',
        '`!join` : Join your voice channel',
        '`!live` : Show standby screen',
        '`!live <channel | link | search>` : Watch TV, YouTube, Drive, or radio',
        '`!live <option>` : Change settings while playing',
        '`!cam <channel | link | search>` : Share via camera',
        '`!status` : Check what is playing',
        '`!stop` : Stop playback (stay in voice)',
        '`!leave` : Stop and leave voice',
    ]
    opt_lines = [
        '`--mic` / `--stream` : Audio source (TV defaults to Mic)',
        '`--r=<size>` : Quality (`480`, `720`, `1080`, `1280x720`)',
        '`--f=<fps>` : Smoothness (`1` to `60`)',
        '`--ar=<w:h>` : Aspect ratio (`16:9`, `4:3`, `2.40:1`)',
        '`--st=<link|this>` : Subtitle file',
        '`--p=<SD|HD>` : Quick preset (`SD` 480p / `HD` 720p)',
        '`--t="<title>"` : Custom title',
    ]
    note = (
        f'\n\nWhen {VOTE_MIN_VIEWERS}+ viewers are watching, changing channels asks for a '
        f'{VOTE_TIMEOUT_SECONDS}s reaction vote. Stop and leave require the host or a solo viewer.'
    )
    description = '**Controls**\n' + '\n'.join(ctrl_lines) + '\n\n**Options**\n' + '\n'.join(opt_lines) + note
    await _send_control(
        ctx,
        title=f'Help: @{bot_name}',
        description=description,
        color=EMBED_COLOR_INFO,
        footer=DEFAULT_FOOTER,
    )


@bot.command(name='join')
async def cmd_join(ctx: commands.Context) -> None:
    if not _is_human_caller(ctx):
        return
    if not ctx.guild:
        await _send_control(
            ctx,
            title='Unavailable',
            description='Use this command inside a server.',
            color=EMBED_COLOR_ERR,
        )
        return
    existing_vc = ctx.guild.voice_client
    if not _is_owner(ctx) and existing_vc is not None and existing_vc.channel is not None:
        if _is_bot_playing_media(ctx.guild.id) or len(_vc_human_viewers(existing_vc.channel)) >= VOTE_MIN_VIEWERS:
            await _send_control(
                ctx,
                title='Busy',
                description=f'Currently active in **{existing_vc.channel.name}**.',
                color=EMBED_COLOR_WARN,
            )
            return
    vc = await _ensure_voice(ctx)
    if vc is None:
        return
    existing_pin = pinned_voice.get(ctx.guild.id)
    _set_voice_pin(
        ctx.guild.id,
        vc.channel.id,
        ctx.author.id,
        resume_live=bool(existing_pin.get('resume_live')) if existing_pin else False,
        was_standby=bool(existing_pin.get('was_standby')) if existing_pin else False,
    )
    await _send_control(
        ctx,
        title='Joined',
        description=f'Joined **{vc.channel.name}**.',
        color=EMBED_COLOR_OK,
        footer=DEFAULT_FOOTER,
    )


async def _recover_voice_state(guild: discord.Guild, pin: dict[str, object], *, was_disconnect: bool) -> None:
    from discord.voice_state import ConnectionFlowState

    delay = 1.5 if was_disconnect else 1.0
    await asyncio.sleep(delay)
    target_id = pin.get('channel_id')
    if not isinstance(target_id, int):
        pin['recovering'] = False
        return
    try:
        for attempt in range(1, 4):
            if pinned_voice.get(guild.id) is not pin:
                return
            target_channel = guild.get_channel(target_id)
            if not isinstance(target_channel, (discord.VoiceChannel, discord.StageChannel)):
                return
            try:
                old_sc = active_streams.pop(guild.id, None)
                if old_sc is not None:
                    if old_sc.is_connected():
                        try:
                            await asyncio.wait_for(old_sc.disconnect(force=True), timeout=4.0)
                        except Exception:
                            pass
                        await asyncio.sleep(0.8)
                    else:
                        old_sc._detach_rtcp_listener()
                        await bot.loop.run_in_executor(None, old_sc.stop)
                        try:
                            await asyncio.wait_for(
                                old_sc._connection.soft_disconnect(with_state=ConnectionFlowState.disconnected),
                                timeout=4.0,
                            )
                        except Exception:
                            pass
                        old_sc.cleanup()

                vc = guild.voice_client
                if vc is None:
                    vc = await target_channel.connect(cls=discord.VideoVoiceClient, self_deaf=True)
                elif not isinstance(vc, discord.VideoVoiceClient) or not vc.is_connected():
                    try:
                        await asyncio.wait_for(vc.disconnect(force=True), timeout=4.0)
                    except Exception:
                        pass
                    vc = await target_channel.connect(cls=discord.VideoVoiceClient, self_deaf=True)
                elif vc.channel.id != target_channel.id:
                    await vc.move_to(target_channel)
                    await asyncio.sleep(0.8)

                if isinstance(target_channel, discord.StageChannel) and guild.me:
                    try:
                        await guild.me.edit(suppress=False)
                    except Exception:
                        pass

                if pinned_voice.get(guild.id) is not pin or not pin.get('resume_live'):
                    return

                stream_client = await _ensure_stream_client(guild.id, vc)
                audio_target = str(pin.get('audio_target') or STREAM_OPTIONS.audio_target)
                slate_opts = _make_slate_options(audio_target)
                sess = active_sessions.get(guild.id)
                if pin.get('was_standby') or sess is None:
                    await stream_client.play_slate(
                        'No Live',
                        subtitle='Waiting for source',
                        spinner=False,
                        fps=DEFAULT_SLATE_FPS,
                        watermark=ENGINE_WATERMARK,
                        options=slate_opts,
                    )
                    print(f'[GUARD] Auto-recovered to {target_channel.name} (No Live standby).')
                    return

                prev_args = sess.get('args')
                if not isinstance(prev_args, LiveCommandArgs):
                    return
                sub_path = sess.get('sub_path') if isinstance(sess.get('sub_path'), str) else None
                cached_resolved = sess.get('resolved') if isinstance(sess.get('resolved'), dict) else None
                is_playlist = bool(re.search(r'\.(?:m3u8?|mpd)(?:$|[?#])', prev_args.target, re.IGNORECASE))
                is_live_src = (
                    bool(sess.get('is_live'))
                    or is_playlist
                    or (_resolve_tv_channel(prev_args.target) is not None)
                )
                resume_seconds: float | None = None
                if not is_live_src:
                    base_off = float(sess.get('offset_s', 0.0))  # type: ignore[arg-type]
                    started = float(sess.get('started_mono', time.monotonic()))  # type: ignore[arg-type]
                    resume_seconds = max(0.0, base_off + (time.monotonic() - started))

                await stream_client.play_slate(
                    'Loading...',
                    spinner=True,
                    fps=DEFAULT_SLATE_FPS,
                    watermark=ENGINE_WATERMARK,
                    options=slate_opts,
                )
                video_url, label, opts, _, resolved_meta = await _prepare_stream(
                    prev_args.target,
                    parsed_args=prev_args,
                    subtitle_path=sub_path,
                    start_time_seconds=resume_seconds,
                    cached_resolved=cached_resolved,
                )
                if pinned_voice.get(guild.id) is not pin or not stream_client.is_connected():
                    return
                recover_streamer_ref: dict[str, object] = {}
                recover_after = _make_stream_after(guild, stream_client, recover_streamer_ref, slate_opts)
                await stream_client.play(
                    video_url,
                    options=opts,
                    after=recover_after,
                    seamless=stream_client.is_playing(),
                )
                recover_streamer_ref['streamer'] = stream_client._streamer
                sess['offset_s'] = resume_seconds or 0.0
                sess['started_mono'] = time.monotonic()
                if _resolve_tv_channel(prev_args.target) is None and resolved_meta is not None:
                    sess['resolved'] = resolved_meta
                print(f'[GUARD] Auto-recovered to {target_channel.name} and resumed {label}.')
                return
            except Exception as exc:
                print(f'[GUARD] Auto-recovery failed (attempt {attempt}/3): {type(exc).__name__}: {exc}')
                stale_sc = active_streams.pop(guild.id, None)
                if stale_sc is not None:
                    try:
                        await asyncio.wait_for(
                            stale_sc._connection.soft_disconnect(with_state=ConnectionFlowState.disconnected),
                            timeout=3.0,
                        )
                    except Exception:
                        pass
                    stale_sc.cleanup()
                if attempt < 3:
                    await asyncio.sleep(1.5 * attempt)
    finally:
        pin['recovering'] = False


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    del before
    if not bot.user or member.id != bot.user.id:
        return
    pin = pinned_voice.get(member.guild.id)
    if pin is None:
        return
    target_id = pin.get('channel_id')
    if not isinstance(target_id, int):
        return
    if after.channel is not None and after.channel.id == target_id:
        return
    if pin.get('recovering'):
        return
    now = time.monotonic()
    last_attempt = float(pin.get('last_attempt_mono', 0.0))  # type: ignore[arg-type]
    if (now - last_attempt) < 2.0:
        return
    pin['recovering'] = True
    pin['last_attempt_mono'] = now
    bot.loop.create_task(_recover_voice_state(member.guild, pin, was_disconnect=after.channel is None))


@bot.command(name='live', aliases=['dvideo', 'pvideo', 'playvideo', 'pv'])
async def cmd_live(ctx: commands.Context, *, target: str = '') -> None:
    if not _is_human_caller(ctx):
        return
    if not ctx.guild:
        await _send_control(
            ctx,
            title='Unavailable',
            description='Use this command inside a server.',
            color=EMBED_COLOR_ERR,
        )
        return

    try:
        parsed_args = _parse_live_args(target)
    except ValueError as exc:
        await _send_control(ctx, title='Invalid Option', description=f'`{exc}`', color=EMBED_COLOR_ERR)
        return
    prev_session = active_sessions.get(ctx.guild.id)
    is_override = (
        not parsed_args.target
        and parsed_args.has_flags
        and prev_session is not None
        and ctx.guild.id in active_streams
        and active_streams[ctx.guild.id].is_connected()
    )
    resume_seconds: float | None = None
    cached_resolved: dict[str, object] | None = None
    old_sub_path: str | None = None
    if is_override and prev_session is not None:
        prev_args = prev_session['args']
        assert isinstance(prev_args, LiveCommandArgs)
        parsed_args = _merge_live_args(prev_args, parsed_args)
        resolved_target = prev_args.target
        old_sub_path = prev_session.get('sub_path')  # type: ignore[assignment]
        cached_resolved = prev_session.get('resolved')  # type: ignore[assignment]
        is_playlist = bool(re.search(r'\.(?:m3u8?|mpd)(?:$|[?#])', resolved_target, re.IGNORECASE))
        is_live_src = bool(prev_session.get('is_live')) or is_playlist or (_resolve_tv_channel(resolved_target) is not None)
        if not is_live_src:
            base_off = float(prev_session.get('offset_s', 0.0))  # type: ignore[arg-type]
            started = float(prev_session.get('started_mono', time.monotonic()))  # type: ignore[arg-type]
            resume_seconds = max(0.0, base_off + (time.monotonic() - started))
    else:
        resolved_target = parsed_args.target or DEFAULT_STREAM_URL

    audio_target = parsed_args.audio_target or _default_audio_target(resolved_target)
    tv_entry = _resolve_tv_channel(resolved_target) if resolved_target else None
    tv_logo = _get_tv_logo(resolved_target) if resolved_target else None
    display_label = (
        parsed_args.title or (tv_entry[1] if tv_entry else resolved_target) if resolved_target else 'No Live'
    )

    existing_vc = ctx.guild.voice_client
    author_vc = ctx.author.voice.channel if ctx.author.voice else None
    if author_vc is None:
        await _send_control(ctx, title='Voice Required', description='Join a voice channel first.', color=EMBED_COLOR_ERR)
        return
    if existing_vc is not None and existing_vc.channel is not None and author_vc.id != existing_vc.channel.id:
        if not _is_owner(ctx):
            await _send_control(
                ctx,
                title='Wrong Channel',
                description=f'Join **{existing_vc.channel.name}** to control playback.',
                color=EMBED_COLOR_WARN,
            )
            return

    vote_ctrl: _ControlMessage | None = None
    if existing_vc is not None and existing_vc.channel is not None and _is_bot_playing_media(ctx.guild.id):
        viewers = _vc_human_viewers(existing_vc.channel)
        if len(viewers) >= VOTE_MIN_VIEWERS:
            if not resolved_target:
                action_text = 'return to standby'
            elif is_override:
                action_text = 'change playback settings'
            else:
                action_text = f'play {display_label}'
            vote_ctrl = await _run_change_vote(
                ctx,
                viewers=viewers,
                action_text=action_text,
                thumbnail_url=tv_logo,
            )
            if vote_ctrl is None:
                return

    vc = await _ensure_voice(ctx)
    if vc is None:
        return

    slate_opts = _make_slate_options(audio_target)
    stream_client = await _ensure_stream_client(ctx.guild.id, vc)

    if not resolved_target:
        old_sess = active_sessions.pop(ctx.guild.id, None)
        if old_sess:
            _cleanup_temp_file(old_sess.get('sub_path'))  # type: ignore[arg-type]
        if vote_ctrl is not None:
            status_msg = vote_ctrl
            await status_msg.edit(
                title='Standby',
                description='Preparing **No Live** screen...',
                color=EMBED_COLOR_INFO,
            )
        else:
            status_msg = await _send_control(
                ctx,
                title='Standby',
                description='Preparing **No Live** screen...',
                color=EMBED_COLOR_INFO,
            )
        try:
            await stream_client.play_slate(
                'No Live',
                subtitle='Waiting for source',
                spinner=False,
                fps=DEFAULT_SLATE_FPS,
                watermark=ENGINE_WATERMARK,
                options=slate_opts,
            )
            _set_voice_pin(
                ctx.guild.id,
                vc.channel.id,
                ctx.author.id,
                resume_live=True,
                was_standby=True,
                audio_target=audio_target,
            )
            await status_msg.edit(
                title='Standby',
                description=(
                    f'Screen: **No Live**\n'
                    f'Audio: **{_format_audio_label(audio_target)}**\n'
                    'Send `!live <channel | link | search>` to start watching.'
                ),
                color=EMBED_COLOR_LIST,
                footer=DEFAULT_FOOTER,
            )
        except Exception as exc:
            print(f'[LIVE] Failed to start standby slate: {exc}')
            await status_msg.edit(
                title='Standby Failed',
                description='Could not open the standby screen.',
                color=EMBED_COLOR_ERR,
            )
        return

    tv_entry = _resolve_tv_channel(resolved_target)
    tv_logo = _get_tv_logo(resolved_target)
    action_label = 'Updating' if is_override else 'Loading'
    display_label = parsed_args.title or (tv_entry[1] if tv_entry else resolved_target)
    if is_override and prev_session is not None and stream_client.is_playing():
        prev_args_obj = prev_session['args']
        assert isinstance(prev_args_obj, LiveCommandArgs)
        video_unchanged = (
            prev_args_obj.width == parsed_args.width
            and prev_args_obj.height == parsed_args.height
            and prev_args_obj.fps == parsed_args.fps
            and prev_args_obj.aspect_ratio == parsed_args.aspect_ratio
            and prev_args_obj.subtitle == parsed_args.subtitle
            and prev_args_obj.preset == parsed_args.preset
        )
        old_audio_target = prev_args_obj.audio_target or _default_audio_target(resolved_target)
        if video_unchanged and audio_target != old_audio_target:
            try:
                await stream_client.switch_audio_target(audio_target)
                prev_session['args'] = parsed_args
                _set_voice_pin(
                    ctx.guild.id,
                    vc.channel.id,
                    ctx.author.id,
                    resume_live=True,
                    was_standby=False,
                    audio_target=audio_target,
                )
                await _send_control(
                    ctx,
                    title='Audio Updated',
                    description=f'Audio switched to **{_format_audio_label(audio_target)}**.',
                    color=EMBED_COLOR_OK,
                    footer=DEFAULT_FOOTER,
                    thumbnail_url=tv_logo,
                )
            except Exception as exc:
                print(f'[LIVE] Failed to switch audio route: {exc}')
                await _send_control(
                    ctx,
                    title='Audio Switch Failed',
                    description='Could not switch audio. Keeping the current stream.',
                    color=EMBED_COLOR_ERR,
                )
            return

    if vote_ctrl is not None:
        status_msg = vote_ctrl
        await status_msg.edit(
            title=action_label,
            description=f'**{display_label}**\nAudio: **{_format_audio_label(audio_target)}**',
            color=EMBED_COLOR_INFO,
            thumbnail_url=tv_logo,
        )
    else:
        status_msg = await _send_control(
            ctx,
            title=action_label,
            description=f'**{display_label}**\nAudio: **{_format_audio_label(audio_target)}**',
            color=EMBED_COLOR_INFO,
            thumbnail_url=tv_logo,
        )
    new_sub_path: str | None = None
    active_sub_path: str | None = old_sub_path
    use_seamless = is_override and stream_client.is_playing()
    try:
        # Show the animated 60fps spinner while resolving and preparing the next source in the background.
        if not use_seamless:
            await stream_client.play_slate(
                'Loading...',
                spinner=True,
                fps=DEFAULT_SLATE_FPS,
                watermark=ENGINE_WATERMARK,
                options=slate_opts,
            )
            if active_streams.get(ctx.guild.id) is not stream_client or not stream_client.is_connected():
                return
        prev_sub = (
            prev_session['args'].subtitle  # type: ignore[attr-defined]
            if (is_override and prev_session is not None)
            else None
        )
        if is_override and parsed_args.subtitle is not None and parsed_args.subtitle == prev_sub:
            active_sub_path = old_sub_path
        elif parsed_args.subtitle:
            new_sub_path = await _fetch_subtitle(ctx, parsed_args.subtitle)
            active_sub_path = new_sub_path
        video_url, label, opts, _, resolved_meta = await _prepare_stream(
            resolved_target,
            parsed_args=parsed_args,
            subtitle_path=active_sub_path,
            start_time_seconds=resume_seconds,
            cached_resolved=cached_resolved,
        )
        if active_streams.get(ctx.guild.id) is not stream_client or not stream_client.is_connected():
            _cleanup_temp_file(new_sub_path)
            return
        parsed_args.target = resolved_target
        live_streamer_ref: dict[str, object] = {}
        _after = _make_stream_after(ctx.guild, stream_client, live_streamer_ref, slate_opts)

        # Keep the Loading spinner (or current video) animating until the new source's first frame is ready.
        probe = await stream_client.play(
            video_url,
            options=opts,
            after=_after,
            seamless=stream_client.is_playing(),
        )
        live_streamer_ref['streamer'] = stream_client._streamer
        if not is_override and prev_session and prev_session.get('sub_path') != active_sub_path:
            _cleanup_temp_file(prev_session.get('sub_path'))  # type: ignore[arg-type]
        if new_sub_path and old_sub_path and old_sub_path != new_sub_path:
            _cleanup_temp_file(old_sub_path)
        active_sessions[ctx.guild.id] = {
            'args': parsed_args,
            'label': label,
            'resolved': resolved_meta if tv_entry is None else None,
            'is_live': bool(resolved_meta.get('is_live')) if resolved_meta else False,
            'offset_s': resume_seconds or 0.0,
            'started_mono': time.monotonic(),
            'sub_path': active_sub_path,
        }
        _set_voice_pin(
            ctx.guild.id,
            vc.channel.id,
            ctx.author.id,
            resume_live=True,
            was_standby=False,
            audio_target=audio_target,
        )
        has_audio = probe.has_audio or bool(opts.audio_source)
        audio_label = _format_audio_label(audio_target, has_audio)
        if probe.has_video:
            eff_w = getattr(stream_client._streamer, 'effective_width', probe.width or '?')
            eff_h = getattr(stream_client._streamer, 'effective_height', probe.height or '?')
            eff_fps = getattr(stream_client._streamer, 'effective_fps', probe.fps or opts.fps)
            fps_label = f'{float(eff_fps):.2f}'.rstrip('0').rstrip('.')
            quality_label = f'{eff_w}x{eff_h} | {fps_label} fps'
            active_sessions[ctx.guild.id]['quality'] = quality_label
        elif probe.has_audio:
            quality_label = 'Audio Only'
            active_sessions[ctx.guild.id]['quality'] = quality_label
        else:
            quality_label = 'Live'
            active_sessions[ctx.guild.id]['quality'] = quality_label
        sub_label = ' | Subtitles: On' if active_sub_path else ''
        ar_label = f' | Ratio: {opts.aspect_ratio}' if opts.aspect_ratio else ''
        seek_label = f' | From: {int(resume_seconds // 60):02d}:{int(resume_seconds % 60):02d}' if resume_seconds else ''
        await status_msg.edit(
            title='Now Playing',
            description=(
                f'**{label}**\n'
                f'Quality: `{quality_label}`{ar_label}{sub_label}{seek_label}\n'
                f'Audio: **{audio_label}**'
            ),
            color=EMBED_COLOR_OK,
            footer=DEFAULT_FOOTER,
            thumbnail_url=tv_logo,
        )
    except Exception as exc:
        _cleanup_temp_file(new_sub_path)
        print(f'[LIVE] Failed to start stream: {exc}')
        if use_seamless and stream_client.is_playing():
            await status_msg.edit(
                title='Update Failed',
                description='Could not apply that change. Keeping the current stream.',
                color=EMBED_COLOR_ERR,
                thumbnail_url=tv_logo,
            )
            return
        if stream_client.is_connected():
            stale_sess = active_sessions.pop(ctx.guild.id, None)
            if stale_sess:
                _cleanup_temp_file(stale_sess.get('sub_path'))  # type: ignore[arg-type]
            pin = pinned_voice.get(ctx.guild.id)
            if pin is not None and pin.get('resume_live'):
                pin['was_standby'] = True
            try:
                await stream_client.play_slate(
                    'No Live',
                    subtitle='Waiting for source',
                    spinner=False,
                    fps=DEFAULT_SLATE_FPS,
                    watermark=ENGINE_WATERMARK,
                    options=slate_opts,
                )
            except Exception:
                pass
        await status_msg.edit(
            title='Unable to Play',
            description='Could not start this stream. Back to **No Live**.',
            color=EMBED_COLOR_ERR,
        )


@bot.command(name='cam')
async def cmd_cam(ctx: commands.Context, *, target: str = '') -> None:
    if not _is_human_caller(ctx):
        return
    if not ctx.guild:
        await _send_control(ctx, title='Unavailable', description='Use this command inside a server.', color=EMBED_COLOR_ERR)
        return

    try:
        parsed_args = _parse_live_args(target)
    except ValueError as exc:
        await _send_control(ctx, title='Invalid Option', description=f'`{exc}`', color=EMBED_COLOR_ERR)
        return
    resolved_target = parsed_args.target or DEFAULT_STREAM_URL
    if not resolved_target:
        await _send_control(
            ctx,
            title='Usage',
            description='`!cam <channel | link | search>`',
            color=EMBED_COLOR_LIST,
        )
        return

    tv_entry = _resolve_tv_channel(resolved_target)
    tv_logo = _get_tv_logo(resolved_target)
    display_label = parsed_args.title or (tv_entry[1] if tv_entry else resolved_target)
    existing_vc = ctx.guild.voice_client
    author_vc = ctx.author.voice.channel if ctx.author.voice else None
    if author_vc is None:
        await _send_control(ctx, title='Voice Required', description='Join a voice channel first.', color=EMBED_COLOR_ERR)
        return
    if existing_vc is not None and existing_vc.channel is not None and author_vc.id != existing_vc.channel.id:
        if not _is_owner(ctx):
            await _send_control(
                ctx,
                title='Wrong Channel',
                description=f'Join **{existing_vc.channel.name}** to control playback.',
                color=EMBED_COLOR_WARN,
            )
            return

    vote_ctrl: _ControlMessage | None = None
    if existing_vc is not None and existing_vc.channel is not None and _is_bot_playing_media(ctx.guild.id):
        viewers = _vc_human_viewers(existing_vc.channel)
        if len(viewers) >= VOTE_MIN_VIEWERS:
            vote_ctrl = await _run_change_vote(
                ctx,
                viewers=viewers,
                action_text=f'switch camera to {display_label}',
                thumbnail_url=tv_logo,
            )
            if vote_ctrl is None:
                return

    vc = await _ensure_voice(ctx)
    if vc is None:
        return

    if vote_ctrl is not None:
        status_msg = vote_ctrl
        await status_msg.edit(
            title='Loading Camera',
            description=f'**{display_label}**',
            color=EMBED_COLOR_INFO,
            thumbnail_url=tv_logo,
        )
    else:
        status_msg = await _send_control(
            ctx,
            title='Loading Camera',
            description=f'**{display_label}**',
            color=EMBED_COLOR_INFO,
            thumbnail_url=tv_logo,
        )
    temp_sub_path: str | None = None
    try:
        temp_sub_path = await _fetch_subtitle(ctx, parsed_args.subtitle)
        video_url, label, opts, _, _ = await _prepare_stream(
            resolved_target,
            parsed_args=parsed_args,
            subtitle_path=temp_sub_path,
        )
        probe = await vc.play_video(video_url, options=opts, after=lambda _err: _cleanup_temp_file(temp_sub_path))
        if ctx.guild:
            _set_voice_pin(ctx.guild.id, vc.channel.id, ctx.author.id, resume_live=False, was_standby=False)
        has_audio = probe.has_audio or bool(opts.audio_source)
        audio_label = 'On' if has_audio else 'No Audio'
        fps_label = f'{probe.fps:.2f}'.rstrip('0').rstrip('.') if probe.fps else str(opts.fps)
        quality_label = f'{probe.width or "?"}x{probe.height or "?"} | {fps_label} fps' if probe.has_video else 'Audio Only'
        await status_msg.edit(
            title='Camera Live',
            description=f'**{label}**\nQuality: `{quality_label}`\nAudio: **{audio_label}**',
            color=EMBED_COLOR_OK,
            footer=DEFAULT_FOOTER,
            thumbnail_url=tv_logo,
        )
    except Exception as exc:
        _cleanup_temp_file(temp_sub_path)
        print(f'[CAM] Failed to start camera stream: {exc}')
        await status_msg.edit(
            title='Camera Failed',
            description='Could not start camera playback.',
            color=EMBED_COLOR_ERR,
        )


@bot.command(name='status')
async def cmd_status(ctx: commands.Context) -> None:
    if not _is_human_caller(ctx) or not ctx.guild:
        return
    stream_client = active_streams.get(ctx.guild.id)
    if stream_client is not None:
        sess = active_sessions.get(ctx.guild.id)
        if sess is not None and isinstance(sess.get('args'), LiveCommandArgs):
            s_args = sess['args']
            assert isinstance(s_args, LiveCommandArgs)
            label = str(sess.get('label') or s_args.title or s_args.target)
            quality = str(sess.get('quality') or 'Live')
            audio_target = s_args.audio_target or _default_audio_target(s_args.target)
            state_label = 'Paused' if stream_client.is_paused() else ('Playing' if stream_client.is_playing() else 'Idle')
            if sess.get('is_live') or _resolve_tv_channel(s_args.target) is not None:
                time_label = 'Live'
            else:
                base_off = float(sess.get('offset_s', 0.0))  # type: ignore[arg-type]
                started = float(sess.get('started_mono', time.monotonic()))  # type: ignore[arg-type]
                elapsed = max(0, int(base_off + (time.monotonic() - started)))
                time_label = f'{elapsed // 60:02d}:{elapsed % 60:02d}'
            await _send_control(
                ctx,
                title='Now Playing',
                description=(
                    f'**{label}**\n'
                    f'Quality: `{quality}` | Time: `{time_label}`\n'
                    f'Audio: **{_format_audio_label(audio_target)}** | Status: **{state_label}**'
                ),
                color=EMBED_COLOR_OK,
                footer=DEFAULT_FOOTER,
                thumbnail_url=_get_tv_logo(s_args.target),
            )
            return
        await _send_control(
            ctx,
            title='Status',
            description='Screen: **No Live**\nStatus: **Standby**',
            color=EMBED_COLOR_LIST,
            footer=DEFAULT_FOOTER,
        )
        return
    vc = ctx.guild.voice_client
    if isinstance(vc, discord.VideoVoiceClient) and vc.is_playing_video():
        await _send_control(
            ctx,
            title='Status',
            description='Mode: **Camera**\nStatus: **Playing**',
            color=EMBED_COLOR_OK,
            footer=DEFAULT_FOOTER,
        )
        return
    await _send_control(ctx, title='Status', description='Nothing is playing right now.', color=EMBED_COLOR_WARN)


@bot.command(name='stop')
async def cmd_stop(ctx: commands.Context) -> None:
    if not _is_human_caller(ctx) or not ctx.guild:
        return
    if not _is_owner(ctx):
        cur_vc = ctx.guild.voice_client
        author_vc = ctx.author.voice.channel if ctx.author.voice else None
        is_solo_here = (
            cur_vc is not None
            and cur_vc.channel is not None
            and author_vc is not None
            and author_vc.id == cur_vc.channel.id
            and len(_vc_human_viewers(cur_vc.channel)) <= 1
        )
        if not is_solo_here:
            await _send_control(
                ctx,
                title='Restricted',
                description='Only the host or a solo viewer can stop playback.',
                color=EMBED_COLOR_WARN,
            )
            return
    pin = pinned_voice.get(ctx.guild.id)
    if pin is not None:
        pin['resume_live'] = False
        pin['was_standby'] = False
    old_sess = active_sessions.pop(ctx.guild.id, None)
    if old_sess:
        _cleanup_temp_file(old_sess.get('sub_path'))  # type: ignore[arg-type]
    stream_client = active_streams.pop(ctx.guild.id, None)
    if stream_client is not None:
        try:
            await asyncio.wait_for(stream_client.disconnect(force=True), timeout=5.0)
        except Exception as exc:
            print(f'[STOP] Stream disconnect warning: {type(exc).__name__}')
    vc = ctx.guild.voice_client
    if isinstance(vc, discord.VideoVoiceClient) and vc.is_playing_video():
        await bot.loop.run_in_executor(None, vc.stop_video)
    await _send_control(
        ctx,
        title='Stopped',
        description='Playback stopped. Still in voice.',
        color=EMBED_COLOR_WARN,
    )


@bot.command(name='leave')
async def cmd_leave(ctx: commands.Context) -> None:
    if not _is_human_caller(ctx) or not ctx.guild:
        return
    if not _is_owner(ctx):
        cur_vc = ctx.guild.voice_client
        author_vc = ctx.author.voice.channel if ctx.author.voice else None
        is_solo_here = (
            cur_vc is not None
            and cur_vc.channel is not None
            and author_vc is not None
            and author_vc.id == cur_vc.channel.id
            and len(_vc_human_viewers(cur_vc.channel)) <= 1
        )
        if not is_solo_here:
            await _send_control(
                ctx,
                title='Restricted',
                description='Only the host or a solo viewer can make the bot leave.',
                color=EMBED_COLOR_WARN,
            )
            return
    pinned_voice.pop(ctx.guild.id, None)
    old_sess = active_sessions.pop(ctx.guild.id, None)
    if old_sess:
        _cleanup_temp_file(old_sess.get('sub_path'))  # type: ignore[arg-type]
    stream_client = active_streams.pop(ctx.guild.id, None)
    if stream_client is not None:
        try:
            await asyncio.wait_for(stream_client.disconnect(force=True), timeout=5.0)
        except Exception as exc:
            print(f'[LEAVE] Stream disconnect warning: {type(exc).__name__}')
    vc = ctx.guild.voice_client
    if vc is not None:
        try:
            await asyncio.wait_for(vc.disconnect(force=True), timeout=5.0)
        except Exception as exc:
            print(f'[LEAVE] Voice disconnect warning: {type(exc).__name__}')
    await _send_control(ctx, title='Left Voice', description='Disconnected from voice.', color=EMBED_COLOR_WARN)


def _register_tv_shortcut(code: str) -> None:
    @bot.command(name=code)
    async def _shortcut(ctx: commands.Context, *, extra: str = '') -> None:
        merged = f'{code} {extra}'.strip()
        await cmd_live(ctx, target=merged)


for _tv_code in TV_CHANNELS:
    _register_tv_shortcut(_tv_code)


bot.run(TOKEN)
