"""Minimal Discord music player: slash summon, buttons, modal, streaming voice."""
import asyncio
import gc
import hashlib
import json
import logging
import math
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

import discord
import yt_dlp

log = logging.getLogger(__name__)


def _int_env(name: str, default: int, lo: int | None = None, hi: int | None = None) -> int:
    """Baca env var integer dengan aman.

    Satu typo di .env (mis. 'AFK_TIMEOUT_SECONDS=180s') tidak boleh membuat bot
    gagal start saat import: nilai tidak valid -> default + warning (H2). Nilai
    valid tapi di luar rentang dijepit ke [lo, hi] (L5) agar MIX_RESULT_LIMIT=0
    tidak membuat yt-dlp mengembalikan nol lagu dan AFK_TIMEOUT_SECONDS=1 tidak
    memutus bot seketika.
    """
    raw = os.environ.get(name, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        log.warning('Nilai env %s=%r tidak valid, memakai default %s', name, raw, default)
        return default
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value


def format_duration(seconds: int | float | None) -> str:
    if seconds is None or isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
        return "Live / Unknown"
    s = int(seconds)
    hours = s // 3600
    minutes = (s % 3600) // 60
    secs = s % 60
    if hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    return f"{minutes}m {secs}s"


@dataclass(slots=True)
class Track:
    title: str
    url: str  # stable page URL, not an expiring googlevideo URL
    requester: str
    duration: int = 0
    duration_str: str = "Unknown"
    author: str = "Unknown"
    stream_url: str | None = field(default=None, compare=False)
    stream_ts: float | None = field(default=None, compare=False)


DEFAULT_VOLUME = 0.5


def get_default_volume() -> float:
    raw = os.getenv('DEFAULT_VOLUME')
    if raw is not None:
        try:
            val = float(raw)
            if 0.0 <= val <= 2.0:
                return val
        except (ValueError, TypeError):
            pass
    return DEFAULT_VOLUME


class SafeDeque(deque):
    """Deque dengan iterasi aman untuk mencegah RuntimeError deque mutated during iteration."""
    def __iter__(self):
        for _ in range(10):
            try:
                return iter(list(super().__iter__()))
            except RuntimeError:
                pass
        return iter([])

    def __contains__(self, item):
        for _ in range(10):
            try:
                return super().__contains__(item)
            except RuntimeError:
                pass
        return False


@dataclass
class QueueState:
    queue: deque[Track] = field(default_factory=SafeDeque)
    history: deque[Track] = field(default_factory=SafeDeque)
    current: Track | None = None
    volume: float = field(default_factory=get_default_volume)
    loop_mode: str = 'off'  # 'off', 'track', 'queue'
    autoplay: bool = False
    # Sisa kandidat YouTube Mix yang belum diputar. Disimpan di state (bukan lokal
    # per advance()) agar satu ekstraksi Mix melayani banyak lagu AutoPlay.
    autoplay_candidates: list[Track] = field(default_factory=list)
    generation: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    message: discord.Message | None = None
    now_message: discord.Message | None = None
    text_channel_id: int | None = None
    _skip_armed: bool = False  # skip/back manual: after() basi, advance manual yang jalan
    _skip_pending: bool = False  # skip ditekan saat advance() sedang ekstraksi (M4)
    _advancing: int = 0  # jumlah advance() yang benar-benar di fase ekstraksi/putar (dipakai skip & guard)
    consecutive_playback_errors: int = 0
    idle_task: asyncio.Task | None = None
    empty_task: asyncio.Task | None = None
    afk_task: asyncio.Task | None = None
    afk_paused: bool = False
    refresh_task: asyncio.Task | None = None
    _refresh_pending: bool = False
    announce_task: asyncio.Task | None = None
    # Prefetch stream lagu berikutnya (lihat MusicBot._prefetch_next).
    prefetch_task: asyncio.Task | None = None
    prefetch_job: asyncio.Future | None = None  # ekstraksi prefetch yang sedang jalan
    prefetch_track: Track | None = None  # track yang sedang diekstraksi prefetch_job
    track_started_at: float | None = None  # time.monotonic() saat current mulai diputar
    _advance_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _advance_pending: bool = False
    _last_skip_time: float = 0.0
    _last_pause_time: float = 0.0
    _last_back_time: float = 0.0
    _last_volume_time: float = 0.0
    _last_shuffle_time: float = 0.0
    _last_loop_time: float = 0.0
    _last_autoplay_time: float = 0.0


GuildState = QueueState


def _retire_skipped(state: QueueState, track: Track | None) -> None:
    """Catat track yang di-skip ke history; di loop 'queue' ia tetap ikut putaran.

    Handler skip mengosongkan state.current sebelum advance(), sedangkan advance()
    hanya me-append state.current ke ekor antrean saat loop 'queue' — tanpa ini
    lagu yang di-skip hilang dari putaran. Bila antrean kosong (loop satu lagu),
    skip tetap keluar dari lagu itu, sama seperti skip saat ekstraksi.
    Panggil di dalam state.lock.
    """
    if track is None:
        return
    state.history.append(track)
    if len(state.history) > 20:
        state.history.popleft()
    if state.loop_mode == 'queue' and state.queue and not any(t is track for t in state.queue):
        state.queue.append(track)


def _skip_queue_head(state: QueueState) -> None:
    """Buang kepala antrean yang belum diputar; di loop 'queue' pindahkan ke ekor.

    Panggil di dalam state.lock.
    """
    if not state.queue:
        return
    skipped = state.queue.popleft()
    if state.loop_mode == 'queue' and state.queue:
        state.queue.append(skipped)


def _take_autoplay_candidate(state: QueueState, played_urls: set[str]) -> Track | None:
    """Ambil kandidat AutoPlay berikutnya yang belum pernah diputar. Panggil di dalam state.lock."""
    while state.autoplay_candidates:
        candidate = state.autoplay_candidates.pop(0)
        if candidate.url not in played_urls:
            return candidate
    return None


def _autoplay_seeds(state: QueueState) -> tuple[list[str], list[str], set[str]]:
    """(judul seed, URL seed, URL yang sudah diputar) untuk AutoPlay. Panggil di dalam state.lock."""
    recent = list(state.history)[-5:]
    seed_titles = [t.title for t in recent]
    seed_urls = [t.url for t in recent]
    played_urls = {t.url for t in list(state.history)[-20:]}
    if state.current:
        seed_titles.append(state.current.title)
        seed_urls.append(state.current.url)
        played_urls.add(state.current.url)
    return seed_titles, seed_urls, played_urls


def _stream_expiry(url: str | None) -> float | None:
    """Waktu kedaluwarsa URL googlevideo (parameter expire=, detik epoch)."""
    if not url:
        return None
    match = _STREAM_EXPIRE_RE.search(url)
    return float(match.group(1)) if match else None


def _stream_fresh(track: Track, now: float | None = None) -> bool:
    """Apakah URL stream ter-cache masih berlaku sampai track ini selesai diputar?

    Memakai expire= milik YouTube (umumnya ±6 jam): batas tetap 30 menit dulu
    memicu ekstraksi ulang untuk URL yang masih berlaku berjam-jam. URL harus
    bertahan sepanjang lagu karena ffmpeg -reconnect memakai URL yang sama.
    """
    if not track.stream_url or not track.stream_ts:
        return False
    now = time.time() if now is None else now
    expire = _stream_expiry(track.stream_url)
    if expire is None:
        return now - track.stream_ts < STREAM_URL_TTL
    return now + (track.duration or 0) + STREAM_EXPIRY_MARGIN < expire


def _prefetch_delay(state: QueueState) -> float:
    """Detik sampai prefetch dimulai: PREFETCH_LEAD_SECONDS sebelum current habis.

    Jeda (pause) tidak dihitung, jadi perkiraan bisa terlalu awal — aman, karena
    URL berlaku berjam-jam dan dicek ulang oleh _stream_fresh saat diputar.
    """
    current = state.current
    started = state.track_started_at
    if current is None or started is None or not current.duration:
        return 0.0
    remaining = current.duration - (time.monotonic() - started)
    return max(0.0, remaining - PREFETCH_LEAD_SECONDS)

# Batas konkurensi ekstraksi yt-dlp agar STB RAM kecil tidak OOM (C4/M3).
EXTRACT_SEM = asyncio.Semaphore(2)
MAX_QUEUE = 500
# Batas kedua lapis untuk stall buffer: mana yang tercapai lebih dulu.
# - MAX_ERROR_STREAK: jumlah miss berurutan (tiap miss = 0,3 dtk queue timeout) ~15 dtk.
# - STALL_EOF_SECONDS: batas wall-clock nyata, tahan jitter CDN sampai 4 dtk
#   sebelum dianggap EOF dan lagu lanjut. 1 dtk terlalu agresif (lagu loncat).
MAX_ERROR_STREAK = 50
STALL_EOF_SECONDS = 4.0
MAX_TRACK_RETRIES = 3
# Jeda dasar sebelum mencoba ulang lagu yang gagal karena gangguan sementara
# (TransientExtractionError); dikalikan nomor percobaan.
TRANSIENT_RETRY_DELAY = 2.0
# Lagu maksimum yang diambil dari satu playlist/channel.
MAX_PLAYLIST_TRACKS = 100
# Stream lagu berikutnya diekstraksi selagi lagu sekarang masih diputar, mulai
# sekian detik sebelum lagu habis. Tanpa ini ada jeda hening antar lagu sepanjang
# waktu ekstraksi (1,5–5 dtk di x86, lebih lama di STB ARM).
PREFETCH_LEAD_SECONDS = 60.0
# Umur maksimum URL stream bila URL tidak memuat parameter expire=.
STREAM_URL_TTL = 1800
# URL stream harus masih berlaku sepanjang durasi lagu + margin ini.
STREAM_EXPIRY_MARGIN = 300
_STREAM_EXPIRE_RE = re.compile(r'[?&/]expire[=/](\d{9,11})(?!\d)')
AFK_TIMEOUT_SECONDS = _int_env('AFK_TIMEOUT_SECONDS', 180, lo=1)


def get_afk_timeout() -> float:
    raw = os.getenv('AFK_TIMEOUT_SECONDS')
    if raw is not None:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return val
        except (ValueError, TypeError):
            pass
    return float(AFK_TIMEOUT_SECONDS)


# --- H3: batas thread yt-dlp yang benar-benar hidup ------------------------
# EXTRACT_SEM membatasi KONKURENSI coroutine. Pembatalan asyncio.wait_for pada
# `async with EXTRACT_SEM` memang mengembalikan slot semaphore (terverifikasi:
# sem._value kembali ke 2 setelah timeout) — jadi klaim "semaphore bocor" tidak
# berlaku untuk pola `async with`. MASALAH NYATA: thread yt-dlp yang menggantung
# tidak bisa dibatalkan; ia terus berjalan dan memakai memori. Karena slot
# semaphore sudah dilepas, pemanggil berikutnya bisa memulai thread BARU,
# sehingga saat YouTube 429 beruntun jumlah thread yt-dlp hidup membengkak
# (puluhan MB per thread di STB RAM kecil -> risiko OOM).
# MAX_EXTRACT_THREADS adalah batas keras thread nyata; dihitung di DALAM thread
# (try/finally) sehingga thread zombie pun tetap terhitung.
MAX_EXTRACT_THREADS = 4
_EXTRACT_THREADS = 0
_EXTRACT_THREADS_LOCK = threading.Lock()


class TransientExtractionError(ValueError):
    """Kegagalan ekstraksi sementara (server sibuk, rate limit 429), bukan lagu rusak.

    advance() mencoba ulang lagu yang sama dengan jeda alih-alih memindahkannya
    ke ekor antrean. Subclass ValueError agar pesan ramah tetap tampil di /play.
    """


class ExtractionBusy(TransientExtractionError):
    """Thread ekstraksi hidup sudah mencapai batas (H3).

    Subclass ValueError agar jalur /play yang sudah menangkap ValueError
    menampilkan pesan ramah ke pengguna tanpa perubahan di pemanggil.
    """


def _reserve_extract_slot() -> bool:
    """F3: reservasi slot secara atomik (check+increment dalam satu lock).

    Versi lama melakukan check-then-act: dua coroutine bisa sama-sama lolos
    pengecekan `_EXTRACT_THREADS >= MAX_EXTRACT_THREADS` sebelum salah satunya
    sempat menaikkan counter, sehingga batas keras bisa terlampaui sesaat.
    Sekarang pengecekan dan penambahan tidak bisa disela.
    """
    global _EXTRACT_THREADS
    with _EXTRACT_THREADS_LOCK:
        if _EXTRACT_THREADS >= MAX_EXTRACT_THREADS:
            return False
        _EXTRACT_THREADS += 1
        return True


def _release_extract_slot() -> None:
    global _EXTRACT_THREADS
    with _EXTRACT_THREADS_LOCK:
        if _EXTRACT_THREADS > 0:
            _EXTRACT_THREADS -= 1


class _ExtractSlot:
    __slots__ = ('started', 'released', 'lock')

    def __init__(self):
        self.started = False
        self.released = False
        self.lock = threading.Lock()

    def mark_started(self) -> bool:
        with self.lock:
            if self.released:
                return False
            self.started = True
            return True

    def release_if_unstarted(self) -> None:
        with self.lock:
            if not self.started and not self.released:
                self.released = True
                _release_extract_slot()


def _tracked_extract(arg1, *args, **kwargs):
    """Jalankan func di thread; slot sudah direservasi pemanggil, lepas di finally.

    Slot dilepas DI DALAM thread (bukan oleh coroutine) supaya thread yt-dlp yang
    menggantung tetap terhitung walau `wait_for` sudah timeout dan coroutine-nya
    dibatalkan. Jika coroutine dibatalkan sebelum thread mulai, slot dilepas aman.
    """
    if isinstance(arg1, _ExtractSlot):
        slot = arg1
        func = args[0]
        f_args = args[1:]
    else:
        slot = None
        func = arg1
        f_args = args

    if slot is not None and not slot.mark_started():
        return None
    try:
        return func(*f_args, **kwargs)
    finally:
        _release_extract_slot()


async def run_extract(func, *args, timeout: float = 60, **kwargs):
    """Jalankan func di thread dengan timeout + batas thread zombie (H3).

    Menggantikan pola `async with EXTRACT_SEM: await asyncio.wait_for(
    asyncio.to_thread(...))` di semua jalur ekstraksi.
    """
    async with EXTRACT_SEM:
        # Reservasi slot SETELAH semaphore didapat: bila akuisisi semaphore
        # dibatalkan, tidak ada slot yang bocor.
        if not _reserve_extract_slot():
            with _EXTRACT_THREADS_LOCK:
                alive = _EXTRACT_THREADS
            log.warning('Ekstraksi ditolak: %d thread yt-dlp masih hidup (batas %d).',
                        alive, MAX_EXTRACT_THREADS)
            raise ExtractionBusy('Server sedang sibuk menyiapkan lagu. Coba lagi sebentar lagi.')
        slot = _ExtractSlot()
        try:
            task = asyncio.to_thread(_tracked_extract, slot, func, *args, **kwargs)
            return await asyncio.wait_for(task, timeout=timeout)
        except BaseException:
            slot.release_if_unstarted()
            raise


def _cookies_file() -> str | None:
    """Lokasi cookies.txt opsional untuk video age-restricted / butuh login.

    Tanpa ini, lagu seperti itu gagal dengan 'Sign in to confirm you're not a
    bot'. Berkas diisi operator sendiri (mis. hasil ekstensi 'Get cookies.txt')
    dan hanya dibaca, tidak pernah ditulis bot. Path bisa diubah lewat
    YTDLP_COOKIES di .env.
    """
    candidates = [
        os.environ.get('YTDLP_COOKIES'),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cookies.txt'),
        os.path.join(os.environ.get('XDG_CONFIG_HOME', ''), 'yt-dlp', 'cookies.txt')
        if os.environ.get('XDG_CONFIG_HOME') else None,
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
    return None


def checked_query(query: str) -> str:
    query = query.strip()
    if not query or len(query) > 500:
        raise ValueError('Judul atau URL lagu harus 1–500 karakter.')
    if query.lower().startswith(('youtube.com/', 'www.youtube.com/', 'm.youtube.com/', 'music.youtube.com/', 'youtu.be/')):
        query = 'https://' + query
    if query.lower().startswith(('http://', 'https://')):
        parsed = urlparse(query)
        hostname = (parsed.hostname or '').lower()
        if hostname not in {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be'}:
            raise ValueError('Hanya tautan HTTPS YouTube/YouTube Music yang didukung.')
        if query[:7].lower() == 'http://':
            query = 'https://' + query[7:]
        elif query[:8].lower() == 'https://':
            query = 'https://' + query[8:]
        return query
    return f'ytsearch1:{query}'


def _js_runtime_works(path: str) -> bool:
    """Cek kandidat JS runtime benar-benar bisa dijalankan (L7).

    `os.path.exists` saja tidak cukup: node rusak / tidak executable di
    /usr/local/bin pernah membayangi node PATH yang sehat sehingga yt-dlp gagal
    menyelesaikan challenge player. Probe `--version` dengan timeout pendek.
    """
    try:
        proc = subprocess.run([path, '--version'], capture_output=True, text=True, timeout=5)
        return proc.returncode == 0
    except Exception:
        return False


def _detect_js_runtime() -> dict:
    candidates = [
        ('node', '/usr/local/bin/node'),
        ('node', shutil.which('node')),
        ('node', '/usr/bin/node'),
        ('deno', shutil.which('deno')),
        ('bun', shutil.which('bun')),
    ]
    seen: set[str] = set()
    for name, path in candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        if os.path.exists(path) and os.access(path, os.X_OK) and _js_runtime_works(path):
            return {name: {'path': path}}
    return {}


_JS_RUNTIME: dict | None = None


def _get_js_runtime() -> dict:
    global _JS_RUNTIME
    if _JS_RUNTIME is None:
        _JS_RUNTIME = _detect_js_runtime()
    return _JS_RUNTIME


METADATA_OPTIONS = {
    'format': 'bestaudio/best',
    'quiet': True,
    'extract_flat': 'in_playlist',
    # Tanpa playlistend yt-dlp menelusuri SEMUA halaman playlist/channel (ribuan
    # entri) walau hanya MAX_PLAYLIST_TRACKS yang dipakai; ekstraksi melewati
    # timeout dan thread-nya tetap hidup memegang slot MAX_EXTRACT_THREADS.
    'playlistend': MAX_PLAYLIST_TRACKS,
    'skip_download': True,
    'socket_timeout': 15,
    'retries': 3,
    'extractor_retries': 3,
    'fragment_retries': 3,
}

STREAM_OPTIONS = {
    'format': 'bestaudio/best',
    'noplaylist': True,
    'quiet': True,
    'skip_download': True,
    'socket_timeout': 15,
    'retries': 3,
    'extractor_retries': 3,
    'fragment_retries': 3,
}

# YouTube Mix (radio `list=RD<id>`): berapa entri playlist yang diekstrak.
MIX_RESULT_LIMIT = _int_env('MIX_RESULT_LIMIT', 15, lo=1, hi=50)

# Salinan METADATA_OPTIONS + playlistend (tanpa noplaylist) agar yt-dlp mau
# mengikuti playlist Mix. extract_flat='in_playlist' sudah dibawa dari
# METADATA_OPTIONS. Dict dasar ini TIDAK dimutasi; opsi per-panggilan dibuat
# lewat _mix_options(limit).
MIX_OPTIONS = {
    **METADATA_OPTIONS,
    'playlistend': MIX_RESULT_LIMIT,
}

# Cookies opsional (video age-restricted / butuh login). Dibaca ulang di tiap
# ekstraksi lewat _with_cookies(), jadi menaruh cookies.txt langsung terpakai
# tanpa restart bot. Lihat _cookies_file().
if _cookies_file():
    log.info('Cookies yt-dlp terdeteksi dari %s', _cookies_file())


def _with_cookies(options: dict) -> dict:
    """Salinan options + cookiefile bila berkas cookies tersedia saat ini."""
    path = _cookies_file()
    if not path:
        return options
    merged = dict(options)
    merged['cookiefile'] = path
    return merged


def _ydl_options(options: dict) -> dict:
    """Opsi yt-dlp lengkap dengan cookies dan lazy js_runtimes."""
    opts = _with_cookies(options)
    rt = _get_js_runtime()
    if rt:
        if opts is options:
            opts = dict(options)
        opts['js_runtimes'] = rt
    return opts


_RUNTIME_STATE_LOCK = threading.Lock()
_RUNTIME_STATE_SEQ = 0
_RUNTIME_STATE_LAST_SEQ = 0
_RUNTIME_LISTENERS_LAST_SEQ = 0
# O1: skip-cache penulisan state.json. Payload di-hash TANPA field updated_at;
# bila hash sama dengan tulisan terakhir dan tulisan itu masih lebih baru dari
# STATE_REFRESH_SECONDS, penulisan besar state.json dilewati (listeners.json
# yang kecil tetap ditulis tiap siklus agar cek kesegaran 60 dtk di update.sh
# tidak berubah). Tulisan eMMC saat bot idle turun dari tiap 30 dtk menjadi
# sekali per ~3 menit; perubahan state apa pun tetap langsung ditulis.
STATE_REFRESH_SECONDS = 180.0
_RUNTIME_STATE_PATH_KEY: str | None = None
_RUNTIME_STATE_STRUCT_HASH: str | None = None
_RUNTIME_STATE_LAST_WRITE_MONO: float = 0.0


def _state_struct_hash(payload: dict) -> str:
    """Hash payload state tanpa updated_at (satu-satunya field yang berubah tiap siklus)."""
    structural = {k: v for k, v in payload.items() if k != 'updated_at'}
    return hashlib.sha256(json.dumps(structural, sort_keys=True).encode('utf-8')).hexdigest()


def dump_runtime_state(bot) -> None:
    if getattr(bot, '_stopping', False) or (hasattr(bot, 'is_closed') and bot.is_closed()):
        return
    path = os.environ.get('BOT_STATE_FILE')
    if not path:
        if os.path.isdir('/run/discord-music'):
            path = '/run/discord-music/state.json'
        else:
            path = '/tmp/discord-music-state.json'
    try:
        global _RUNTIME_STATE_SEQ
        with _RUNTIME_STATE_LOCK:
            _RUNTIME_STATE_SEQ += 1
            seq = _RUNTIME_STATE_SEQ
        guilds_data = []
        total_listeners = 0
        active_voice_count = 0
        for g in getattr(bot, 'guilds', []):
            vc = getattr(g, 'voice_client', None)
            connected = bool(vc and getattr(vc, 'channel', None))
            channel_name = None
            listeners = []
            is_playing = False
            is_paused = False
            track_title = None
            queue_len = 0

            if connected and vc and vc.channel:
                active_voice_count += 1
                channel_name = getattr(vc.channel, 'name', None)
                channel_members = [m for m in getattr(vc.channel, 'members', []) if not getattr(m, 'bot', False)]
                listeners = [getattr(m, 'display_name', getattr(m, 'name', 'User')) for m in channel_members]
                total_listeners += len(listeners)
                is_playing = getattr(vc, 'is_playing', lambda: False)()
                is_paused = getattr(vc, 'is_paused', lambda: False)()
                state = bot.states.get(g.id) if hasattr(bot, 'states') else None
                if state:
                    cur_track = getattr(state, 'current', None)
                    if cur_track:
                        track_title = getattr(cur_track, 'title', None)
                    queue_len = len(getattr(state, 'queue', []))

            guilds_data.append({
                'id': str(g.id),
                'name': g.name,
                'member_count': getattr(g, 'member_count', 0),
                'connected': connected,
                'channel_name': channel_name,
                'listeners': listeners,
                'listener_count': len(listeners),
                'is_playing': is_playing,
                'is_paused': is_paused,
                'current_track': track_title,
                'queue_len': queue_len,
            })

        payload = {
            'updated_at': time.time(),
            'bot_user': str(getattr(bot, 'user', '')),
            'bot_id': str(bot.user.id) if getattr(bot, 'user', None) else '',
            'total_guilds': len(guilds_data),
            'active_voice_count': active_voice_count,
            'total_listeners': total_listeners,
            'guilds': guilds_data,
        }
        listeners_path = os.path.join(os.path.dirname(path), "listeners.json")
        listeners_payload = {"total_listeners": total_listeners, "updated_at": time.time()}
        struct_hash = _state_struct_hash(payload)
        # O1: state.json besar dan isinya identik saat bot idle — lewati bila
        # tulisan terakhir untuk path ini ber-hash sama dan masih segar.
        write_state = True
        with _RUNTIME_STATE_LOCK:
            if (_RUNTIME_STATE_PATH_KEY == path
                    and _RUNTIME_STATE_STRUCT_HASH == struct_hash
                    and (time.monotonic() - _RUNTIME_STATE_LAST_WRITE_MONO) < STATE_REFRESH_SECONDS
                    and os.path.exists(path)):
                write_state = False

        def _do_write():
            global _RUNTIME_STATE_LAST_SEQ, _RUNTIME_LISTENERS_LAST_SEQ
            global _RUNTIME_STATE_PATH_KEY, _RUNTIME_STATE_STRUCT_HASH, _RUNTIME_STATE_LAST_WRITE_MONO
            try:
                with _RUNTIME_STATE_LOCK:
                    if seq < _RUNTIME_STATE_LAST_SEQ: return
                # BOT_STATE_FILE bisa berupa nama file polos: dirname '' membuat
                # makedirs melempar FileNotFoundError.
                _dir = os.path.dirname(path)
                if _dir:
                    os.makedirs(_dir, exist_ok=True)
                l_tmp_path = f"{listeners_path}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
                try:
                    with open(l_tmp_path, "w", encoding="utf-8") as f:
                        json.dump(listeners_payload, f)
                    # listeners.json hanya berisi jumlah pendengar dan wajib bisa
                    # dibaca update.sh (user discord-music-updater): world-readable.
                    os.chmod(l_tmp_path, 0o644)
                    with _RUNTIME_STATE_LOCK:
                        if seq >= _RUNTIME_LISTENERS_LAST_SEQ:
                            _RUNTIME_LISTENERS_LAST_SEQ = seq
                            os.replace(l_tmp_path, listeners_path)
                finally:
                    if os.path.exists(l_tmp_path):
                        try:
                            os.remove(l_tmp_path)
                        except Exception:
                            pass

                if write_state:
                    with _RUNTIME_STATE_LOCK:
                        if seq < _RUNTIME_STATE_LAST_SEQ:
                            return
                    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
                    try:
                        with open(tmp_path, 'w', encoding='utf-8') as f:
                            json.dump(payload, f)
                        # state.json memuat nama guild, judul lagu, dan nama pendengar;
                        # cukup dibaca panel (root), jangan world-readable (L3).
                        os.chmod(tmp_path, 0o640)
                        with _RUNTIME_STATE_LOCK:
                            if seq >= _RUNTIME_STATE_LAST_SEQ:
                                _RUNTIME_STATE_LAST_SEQ = seq
                                os.replace(tmp_path, path)
                                _RUNTIME_STATE_PATH_KEY = path
                                _RUNTIME_STATE_STRUCT_HASH = struct_hash
                                _RUNTIME_STATE_LAST_WRITE_MONO = time.monotonic()
                    finally:
                        if os.path.exists(tmp_path):
                            try:
                                os.remove(tmp_path)
                            except Exception:
                                pass
            except Exception as exc:
                log.debug('Gagal menulis state runtime bot: %s', exc)

        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, _do_write)
        except RuntimeError:
            _do_write()
    except Exception as exc:
        log.debug('Gagal menulis state runtime bot: %s', exc)


def dump_runtime_state_offline() -> None:
    path = os.environ.get('BOT_STATE_FILE')
    if not path:
        if os.path.isdir('/run/discord-music'):
            path = '/run/discord-music/state.json'
        else:
            path = '/tmp/discord-music-state.json'
    global _RUNTIME_STATE_LAST_SEQ, _RUNTIME_LISTENERS_LAST_SEQ
    global _RUNTIME_STATE_PATH_KEY, _RUNTIME_STATE_STRUCT_HASH, _RUNTIME_STATE_LAST_WRITE_MONO
    with _RUNTIME_STATE_LOCK:
        _RUNTIME_STATE_LAST_SEQ = max(_RUNTIME_STATE_SEQ, _RUNTIME_STATE_LAST_SEQ) + 1
        _RUNTIME_LISTENERS_LAST_SEQ = max(_RUNTIME_STATE_SEQ, _RUNTIME_LISTENERS_LAST_SEQ) + 1
        # state.json/listeners.json dihapus -> cache skip harus invalidated agar
        # dump berikutnya (bot start ulang) menulis ulang walau hash sama.
        _RUNTIME_STATE_PATH_KEY = None
        _RUNTIME_STATE_STRUCT_HASH = None
        _RUNTIME_STATE_LAST_WRITE_MONO = 0.0
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass
        listeners_path = os.path.join(os.path.dirname(path), "listeners.json")
        try:
            if os.path.exists(listeners_path):
                os.remove(listeners_path)
        except Exception:
            pass


def _persistent_queue_file() -> str:
    path = os.environ.get('QUEUE_STATE_FILE')
    if path:
        return path
    if os.path.isdir('/run/discord-music') and os.access('/run/discord-music', os.W_OK):
        return '/run/discord-music/queue_state.json'
    return '/tmp/discord-music-queue_state.json'


def _track_to_dict(track) -> dict:
    if track is None:
        return {}
    dur_val = getattr(track, 'duration', 0)
    try:
        if dur_val is not None and not isinstance(dur_val, bool) and math.isfinite(dur_val):
            dur = max(0, int(dur_val))
        else:
            dur = 0
    except (ValueError, TypeError, OverflowError):
        dur = 0
    return {
        'title': str(getattr(track, 'title', '') or ''),
        'url': str(getattr(track, 'url', '') or ''),
        'requester': str(getattr(track, 'requester', 'Unknown') or 'Unknown'),
        'duration': dur,
        'duration_str': str(getattr(track, 'duration_str', 'Unknown') or 'Unknown'),
        'author': str(getattr(track, 'author', 'Unknown') or 'Unknown'),
    }


def _dict_to_track(data: dict) -> Track | None:
    if not isinstance(data, dict):
        return None
    url = data.get('url')
    title = data.get('title')
    if not url or not title:
        return None
    dur_val = data.get('duration', 0)
    try:
        if dur_val is not None and not isinstance(dur_val, bool) and math.isfinite(dur_val):
            dur = max(0, int(dur_val))
        else:
            dur = 0
    except (ValueError, TypeError, OverflowError):
        dur = 0
    return Track(
        title=str(title),
        url=str(url),
        requester=str(data.get('requester') or 'Unknown'),
        duration=dur,
        duration_str=str(data.get('duration_str') or 'Unknown'),
        author=str(data.get('author') or 'Unknown'),
    )


def clear_cache() -> None:
    try:
        with yt_dlp.YoutubeDL({'quiet': True}) as ydl:
            ydl.cache.remove()
    except Exception as exc:
        log.debug('Gagal menghapus cache yt-dlp: %s', exc)

    cache_root = os.environ.get('XDG_CACHE_HOME') or '/run/discord-music'
    cache_dirs = [
        os.path.join(cache_root, 'yt-dlp'),
        os.path.expanduser('~/.cache/yt-dlp'),
        '/tmp/yt-dlp',
    ]
    for c_dir in cache_dirs:
        # Tolak path non-absolut: XDG_CACHE_HOME yang di-set tapi kosong pernah
        # menghasilkan 'yt-dlp' relatif CWD sehingga rmtree menghapus direktori
        # kerja bot (M5).
        if not os.path.isabs(c_dir) or not os.path.isdir(c_dir):
            continue
        try:
            shutil.rmtree(c_dir, ignore_errors=True)
        except Exception:
            pass



def extract_stream(url: str) -> dict:
    max_attempts = 2
    data = None
    for attempt in range(max_attempts):
        try:
            with yt_dlp.YoutubeDL(_ydl_options(STREAM_OPTIONS)) as ydl:
                data = ydl.extract_info(url, download=False)
            break
        except (yt_dlp.utils.DownloadError, yt_dlp.utils.ExtractorError) as exc:
            msg = str(exc)
            msg_lower = msg.lower()
            if '429' in msg_lower or 'too many requests' in msg_lower:
                if attempt < max_attempts - 1:
                    log.warning('Rate limit 429 pada extract_stream, retry setelah jeda 2s: %s', url)
                    time.sleep(2.0)
                    continue
                raise TransientExtractionError('YouTube sedang membatasi permintaan bot (Rate Limit 429). Mohon tunggu beberapa saat.') from exc
            if any(k in msg_lower for k in ('confirm your age', 'age-restricted', 'age restricted')):
                raise ValueError('Video terkena batasan usia YouTube (age-restricted). Butuh cookies.txt untuk memutar (simpan di direktori bot atau set YTDLP_COOKIES).') from exc
            raise

    if data and 'entries' in data:
        data = next((entry for entry in data['entries'] if entry), None)
    if not data or not data.get('url'):
        raise ValueError('Stream audio tidak tersedia.')
    if data.get('is_live') or data.get('live_status') == 'is_live':
        raise ValueError('Video siaran langsung (livestream) tidak didukung oleh pemutar audio statis.')
    return data


extract = extract_stream


def _fetch_metadata(target: str) -> dict:
    with yt_dlp.YoutubeDL(_ydl_options(METADATA_OPTIONS)) as ydl:
        return ydl.extract_info(target, download=False)


async def extract_tracks(query: str, requester: str) -> list[Track]:
    target = checked_query(query)
    data = None
    max_attempts = 2
    for attempt in range(max_attempts):
        try:
            data = await run_extract(_fetch_metadata, target, timeout=60)
            break
        except (yt_dlp.utils.DownloadError, yt_dlp.utils.ExtractorError) as exc:
            msg = str(exc)
            msg_lower = msg.lower()
            if '429' in msg_lower or 'too many requests' in msg_lower:
                # ponytail: batasi retry 429 ke 1x backoff 2s; jika butuh distributed IP rotation, gunakan proxy pool
                if attempt < max_attempts - 1:
                    log.warning('YouTube HTTP 429 rate limit saat ekstraksi metadata, backoff 2s (percobaan %d/%d): %s', attempt + 1, max_attempts, target)
                    await asyncio.sleep(2.0)
                    continue
                raise TransientExtractionError('YouTube sedang membatasi permintaan bot (Rate Limit 429). Mohon tunggu beberapa saat.') from exc
            if any(k in msg_lower for k in ('confirm your age', 'age-restricted', 'age restricted')):
                raise ValueError('Video terkena batasan usia YouTube (age-restricted). Butuh cookies.txt untuk memutar (simpan di direktori bot atau set YTDLP_COOKIES).') from exc
            if any(k in msg_lower for k in ('private video', 'video unavailable', 'is unavailable', 'not found')):
                raise ValueError('Lagu tidak tersedia (video privat atau telah dihapus).') from exc
            raise ValueError(f'Gagal mengekstrak lagu: {msg}') from exc

    if not data:
        raise ValueError('Lagu atau playlist tidak ditemukan.')

    return _tracks_from_metadata(data, requester, target)


def _tracks_from_metadata(data: dict, requester: str, target: str) -> list[Track]:
    """Ubah hasil yt-dlp (video tunggal / playlist / hasil pencarian) jadi Track."""
    if data.get('is_live') or data.get('live_status') == 'is_live':
        raise ValueError('Video siaran langsung (livestream) tidak didukung oleh pemutar audio statis.')

    tracks: list[Track] = []
    if 'entries' in data:
        live_skipped = 0
        for entry in data.get('entries') or []:
            if not entry:
                continue
            if entry.get('is_live') or entry.get('live_status') == 'is_live':
                live_skipped += 1
                continue
            title = (entry.get('title') or '').strip()
            # ponytail: saring video private/deleted/unavailable agar tidak mengisi antrean dengan track mati
            if not title or title in ('[Private video]', '[Deleted video]', '[Unavailable video]'):
                continue
            stable_url = entry.get('webpage_url') or entry.get('url')
            if not isinstance(stable_url, str) or not stable_url.startswith('http'):
                vid_id = entry.get('id') or stable_url
                if vid_id:
                    if str(vid_id).startswith('watch?v='):
                        stable_url = f'https://www.youtube.com/{vid_id}'
                    elif str(vid_id).startswith('/watch?v='):
                        stable_url = f'https://www.youtube.com{vid_id}'
                    else:
                        stable_url = f'https://www.youtube.com/watch?v={vid_id}'
                else:
                    stable_url = target
            stream_url = None
            stream_ts = 0.0
            u = entry.get('url')
            if u and u != stable_url and not any(p in u for p in ('youtube.com', 'youtu.be')):
                stream_url = u
                stream_ts = time.time()
            dur_raw = entry.get('duration')
            try:
                if dur_raw is not None and not isinstance(dur_raw, bool) and math.isfinite(dur_raw):
                    dur = max(0, int(dur_raw))
                else:
                    dur = 0
            except (ValueError, TypeError, OverflowError):
                dur = 0
            author = entry.get('uploader') or entry.get('channel') or entry.get('artist') or 'Unknown'
            tracks.append(Track(title, stable_url, requester, duration=dur, duration_str=format_duration(dur), author=author, stream_url=stream_url, stream_ts=stream_ts))
            if len(tracks) >= MAX_PLAYLIST_TRACKS:
                break
        if not tracks and live_skipped > 0:
            raise ValueError('Video siaran langsung (livestream) tidak didukung oleh pemutar audio statis.')
    else:
        title = (data.get('title') or '').strip()
        if not title or title in ('[Private video]', '[Deleted video]', '[Unavailable video]'):
            raise ValueError('Lagu tidak tersedia (video privat atau telah dihapus).')
        stable_url = data.get('webpage_url') or data.get('url')
        if not isinstance(stable_url, str) or not stable_url.startswith('http'):
            vid_id = data.get('id')
            if vid_id:
                if str(vid_id).startswith('watch?v='):
                    stable_url = f'https://www.youtube.com/{vid_id}'
                elif str(vid_id).startswith('/watch?v='):
                    stable_url = f'https://www.youtube.com{vid_id}'
                else:
                    stable_url = f'https://www.youtube.com/watch?v={vid_id}'
            else:
                stable_url = target
        stream_url = None
        stream_ts = 0.0
        u = data.get('url')
        if u and u != stable_url and not any(p in u for p in ('youtube.com', 'youtu.be')):
            stream_url = u
            stream_ts = time.time()
        dur_raw = data.get('duration')
        try:
            if dur_raw is not None and not isinstance(dur_raw, bool) and math.isfinite(dur_raw):
                dur = max(0, int(dur_raw))
            else:
                dur = 0
        except (ValueError, TypeError, OverflowError):
            dur = 0
        author = data.get('uploader') or data.get('channel') or data.get('artist') or 'Unknown'
        tracks.append(Track(title, stable_url, requester, duration=dur, duration_str=format_duration(dur), author=author, stream_url=stream_url, stream_ts=stream_ts))

    if not tracks:
        raise ValueError('Lagu tidak ditemukan atau stream tidak tersedia.')
    return tracks


async def extract_track(query: str, requester: str) -> Track:
    tracks = await extract_tracks(query, requester)
    return tracks[0]


def build_recommendation_queries(history_titles: list[str], current_title: str | None = None) -> list[str]:
    """Susun kueri pencarian rekomendasi dari beberapa lagu terakhir.

    Lagu paling baru dipakai sebagai seed utama, lalu ditambah seed dari
    riwayat sebelumnya sebagai cadangan bila seed utama tidak menghasilkan
    kandidat baru. Kueri di-dedup agar tidak menembak pencarian yang sama
    berkali-kali.
    """
    seeds: list[str] = []
    for title in list(history_titles or []) + ([current_title] if current_title else []):
        clean = _clean_seed_title(title)
        if clean and clean not in seeds:
            seeds.append(clean)
    # Seed terbaru dulu (paling relevan), batasi agar tidak spam pencarian.
    seeds = list(reversed(seeds))[:3]
    queries: list[str] = []
    for seed in seeds:
        queries.append(f'ytsearch5:{seed} related songs mix')
    return queries


def _clean_seed_title(title: str | None) -> str:
    """Bersihkan judul lagu dari noise umum agar pencarian rekomendasi relevan."""
    if not title:
        return ''
    text = str(title)
    # Hapus dulu frasa panjang supaya sisa potongannya tidak tertinggal.
    for noise in ('Official Music Video', 'Official Video', 'Official Audio',
                  'Lyric Video', 'Lyrics Video', 'Music Video', 'Audio Only',
                  'Official', 'Lyrics', 'Audio', 'MV', 'HD', '4K', 'HQ'):
        text = re.sub(r'\b' + re.escape(noise) + r'\b', ' ', text, flags=re.IGNORECASE)
    text = re.sub(r'[\(\)\[\]\{\}]', ' ', text)
    cleaned = re.sub(r'\s+', ' ', text).strip(' -–—|,')
    if not cleaned:
        return str(title).strip()[:200]
    return cleaned[:200]


async def fetch_recommendations(history_titles: list[str], exclude_urls: set[str],
                                requester: str = 'AutoPlay',
                                seed_urls: list[str] | None = None) -> list[Track]:
    """Ambil kandidat lagu rekomendasi berbasis riwayat lagu sebelumnya.

    Bila seed_urls diisi, utamakan YouTube Mix (radio nyata = paling relevan):
    iterasi seed terbaru dulu, kembalikan kandidat pertama yang non-kosong.
    Bila seed_urls kosong / semua mix kosong, fallback ke pencarian teks lama
    (kueri ytsearch5: dari build_recommendation_queries). Menyaring URL yang
    sudah pernah diputar (exclude_urls) supaya AutoPlay tidak mengulang lagu.
    """
    seen: set[str] = set(exclude_urls or set())
    seen_seeds: set[str] = set()

    # --- Prioritas 1: YouTube Mix dari seed URL (terbaru dulu) ---
    for seed_url in reversed(seed_urls or []):
        video_id = extract_video_id(seed_url)
        if not video_id or video_id in seen_seeds:
            continue
        seen_seeds.add(video_id)
        mix_tracks = await fetch_youtube_mix(video_id, seen, requester)
        candidates: list[Track] = []
        for track in mix_tracks:
            if track.url in seen:
                continue
            seen.add(track.url)
            candidates.append(track)
        if candidates:
            return candidates

    # --- Prioritas 2 (fallback): pencarian teks lama ---
    queries = build_recommendation_queries(history_titles)
    candidates = []
    for query in queries:
        try:
            data = await run_extract(_fetch_metadata, query, timeout=60)
        except Exception as exc:
            log.warning('Rekomendasi gagal untuk kueri %r: %s', query, exc)
            continue
        if not data:
            continue
        try:
            found = _tracks_from_metadata(data, requester, query)
        except ValueError:
            continue
        for track in found:
            if track.url in seen:
                continue
            seen.add(track.url)
            candidates.append(track)
        if candidates:
            # Kueri seed pertama sudah menghasilkan kandidat: cukup, hemat kuota.
            break
    return candidates


def _mix_options(limit: int) -> dict:
    """Opsi yt-dlp untuk YouTube Mix, dihitung ulang per-panggilan.

    Menyalin METADATA_OPTIONS (membawa extract_flat='in_playlist') dan
    menambahkan playlistend=limit agar ekstraksi cepat (~1.5s, bukan ~20s).
    TIDAK memutasi dict global, jadi limit berbeda aman dipakai bersamaan.
    """
    return {**METADATA_OPTIONS, 'playlistend': int(limit)}


def _fetch_mix_metadata(url: str, limit: int) -> dict:
    """Ekstraksi sinkron satu halaman YouTube Mix (dipanggil via to_thread)."""
    with yt_dlp.YoutubeDL(_ydl_options(_mix_options(limit))) as ydl:
        return ydl.extract_info(url, download=False)


# Regex videoId YouTube (11 karakter) untuk path non-query (youtu.be, /embed, dst).
_VIDEO_ID_RE = re.compile(r'[A-Za-z0-9_-]{11}')
_VIDEO_ID_PATHS = ('embed', 'shorts', 'live', 'v')


def extract_video_id(url: str | None) -> str | None:
    """Ambil videoId YouTube (11 char) dari URL. None bila tidak bisa.

    Dukung: /watch?v=ID, youtu.be/ID, /embed/ID, /shorts/ID, /live/ID,
    music.youtube.com. Abaikan parameter list= / start_radio=.
    """
    if not url or not isinstance(url, str):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    host = (parsed.hostname or '').lower()
    if not host:
        return None
    if host.startswith('www.'):
        host = host[4:]
    if host not in ('youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be'):
        return None

    # Bentuk query: /watch?v=ID (parameter list=/start_radio= diabaikan).
    if parsed.query:
        try:
            values = parse_qs(parsed.query).get('v')
        except ValueError:
            values = None
        if values:
            candidate = values[0].strip()
            match = _VIDEO_ID_RE.fullmatch(candidate)
            if match:
                return candidate

    # Bentuk path: youtu.be/ID, /embed/ID, /shorts/ID, /live/ID, /v/ID.
    segments = [seg for seg in parsed.path.split('/') if seg]
    if not segments:
        return None
    if host == 'youtu.be':
        candidate = segments[0]
    elif segments[0] in _VIDEO_ID_PATHS and len(segments) >= 2:
        candidate = segments[1]
    else:
        return None
    if not isinstance(candidate, str):
        return None
    cand_clean = candidate.strip()
    match = _VIDEO_ID_RE.fullmatch(cand_clean)
    return cand_clean if match else None


def build_mix_url(video_id: str) -> str:
    """URL YouTube Mix (radio) untuk sebuah videoId."""
    return f'https://www.youtube.com/watch?v={video_id}&list=RD{video_id}&start_radio=1'


async def fetch_youtube_mix(video_id: str, exclude_urls: set[str] | None = None,
                            requester: str = 'AutoPlay',
                            limit: int | None = None) -> list[Track]:
    """Ambil lagu dari YouTube Mix untuk videoId.

    - limit default = MIX_RESULT_LIMIT (playlistend).
    - WAJIB playlistend=limit (tanpa ini ekstraksi ~20s).
    - Pakai _with_cookies(...) + js_runtimes.
    - Buang track yang url-nya ada di exclude_urls.
    - Buang livestream/dead entry (lewat _tracks_from_metadata).
    - Kembalikan list[Track]; KOSONG bila gagal (JANGAN raise ke pemanggil).
    """
    if not video_id:
        return []
    effective_limit = MIX_RESULT_LIMIT if limit is None else limit
    url = build_mix_url(video_id)
    try:
        data = await run_extract(_fetch_mix_metadata, url, effective_limit, timeout=60)
    except Exception as exc:
        log.warning('YouTube Mix gagal untuk videoId %s: %s', video_id, exc)
        return []
    if not data:
        return []
    try:
        tracks = _tracks_from_metadata(data, requester, url)
    except ValueError:
        return []
    excluded = exclude_urls or set()
    return [t for t in tracks if t.url not in excluded]


SILENCE_FRAME = b'\x00' * 3840


class BufferedAudioSource(discord.AudioSource):
    """Menyangga audio PCM ke dalam memori untuk mencegah fluktuasi kecepatan saat terjadi jitter jaringan."""
    def __init__(self, source: discord.AudioSource, buffer_size: int = 150):
        self.source = source
        self.queue: queue.Queue[bytes | None] = queue.Queue(maxsize=buffer_size)
        self.stop_event = threading.Event()
        self.ready_event = threading.Event()
        self._cleaned = False
        self._current_error: Exception | None = None
        self._misses = 0
        self._consecutive_hits = 0
        self._stall_deadline: float | None = None
        self.worker = threading.Thread(target=self._reader, daemon=True)
        self.worker.start()

    def _enqueue(self, item: bytes | None) -> bool:
        # put non-blocking ber-timeout agar stop/cleanup bangunkan thread (C5).
        while not self.stop_event.is_set():
            try:
                self.queue.put(item, timeout=1.0)
                return True
            except queue.Full:
                continue
        return False

    def _reader(self):
        count = 0
        try:
            while not self.stop_event.is_set():
                data = self.source.read()
                if not data:
                    proc = getattr(self.source, '_process', None)
                    if proc and hasattr(proc, 'poll'):
                        ret = proc.poll()
                        if ret not in (None, 0) and not self.stop_event.is_set():
                            self._current_error = RuntimeError(f"FFmpeg process exited with code {ret}")
                    self._enqueue(None)
                    break
                if not self._enqueue(data):
                    break
                count += 1
                threshold = min(10, self.queue.maxsize) if self.queue.maxsize > 0 else 10
                if count >= threshold and not self.ready_event.is_set():
                    self.ready_event.set()
        except Exception as exc:
            if not self.stop_event.is_set():
                self._current_error = exc
            self._enqueue(None)
        finally:
            self.ready_event.set()

    def read(self) -> bytes:
        if not self.ready_event.is_set():
            self.ready_event.wait(timeout=2.0)
            self.ready_event.set()
        if self.stop_event.is_set():
            return b''
        now = time.monotonic()
        if self._stall_deadline is not None and now >= self._stall_deadline and self.queue.empty():
            if self._current_error is None:
                self._current_error = TimeoutError(f"Stream audio terputus (stall > {STALL_EOF_SECONDS}s)")
            return b''
        try:
            data = self.queue.get(timeout=0.3)
            if data is None:
                return b''
            self._consecutive_hits += 1
            if self._consecutive_hits >= 3 or self.queue.qsize() >= 2:
                self._stall_deadline = None
                self._misses = 0
            elif self._stall_deadline is not None:
                # ponytail: deadline diperpanjang 0.1s per chunk saat jitter; jika butuh adaptive window berbasis bitrate, hitung frame duration dinamis
                self._stall_deadline += 0.1
            return data
        except queue.Empty:
            # Stall ffmpeg/network: jangan samarkan jadi hening selamanya (C6).
            # Hitungan miss berurutan tidak cukup — producer yang tersendat-sendat
            # (1 chunk per >0.3s) selalu mereset counter, sehingga EOF tak pernah
            # terjadi dan lagu tidak pernah lanjut. Pakai batas waktu nyata.
            now = time.monotonic()
            if self._stall_deadline is None:
                # Toleransi nyata untuk jitter CDN: 4 detik, bukan 1 detik.
                # Batas 1 detik terlalu agresif — CDN YouTube yang tersendat
                # sesaat membuat lagu loncat tanpa alasan.
                self._stall_deadline = now + STALL_EOF_SECONDS
            self._misses += 1
            self._consecutive_hits = 0
            if self._misses >= MAX_ERROR_STREAK or now >= self._stall_deadline:
                if self._current_error is None:
                    self._current_error = TimeoutError(f"Stream audio terputus (stall > {STALL_EOF_SECONDS}s)")
                return b''
            return SILENCE_FRAME

    def cleanup(self):
        if self._cleaned:
            return
        self._cleaned = True
        self.stop_event.set()
        self.ready_event.set()
        try:
            self.source.cleanup()
        except Exception:
            pass
        if hasattr(self, 'queue'):
            try:
                while True:
                    self.queue.get_nowait()
            except Exception:
                pass
        if self.worker.is_alive() and threading.current_thread() is not self.worker:
            self.worker.join(timeout=0)

    def is_opus(self) -> bool:
        return self.source.is_opus()


def _source_error(source) -> Exception | None:
    """Telusuri rantai wrapper AudioSource untuk menemukan _current_error.

    discord.py hanya memeriksa getattr(self.source, '_current_error', None).
    Di sini source adalah PCMVolumeTransformer yang membungkus
    BufferedAudioSource -> FFmpegPCMAudio; error ffmpeg ada di elemen terdalam,
    sehingga tanpa penelusuran ini kegagalan ffmpeg selalu senyap.
    """
    seen: set[int] = set()
    current = source
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        error = getattr(current, '_current_error', None)
        if error:
            return error
        current = getattr(current, 'original', None) or getattr(current, 'source', None)
    return None


def patch_audio_player():
    # Guard versi discord.py agar monkeypatch tidak diam-diam basi (C-note).
    if getattr(discord.player.AudioPlayer, '_vita_patched', False):
        return

    def _steady_do_run(self):
        self.loops = 0
        self._start = time.perf_counter()

        client = self.client
        play_audio = client.send_audio_packet
        self._speak(discord.player.SpeakingState.voice)

        while not self._end.is_set():
            if not self._resumed.is_set():
                try:
                    self.send_silence()
                except Exception:
                    pass
                self._resumed.wait()
                continue

            data = self.source.read()

            if not data:
                if self._current_error is None:
                    source_error = _source_error(self.source)
                    if source_error:
                        self._current_error = source_error
                self.stop()
                break

            if not client.is_connected():
                connected = client.wait_until_connected(client.timeout)
                if self._end.is_set():
                    return
                if not connected:
                    if self._current_error is None:
                        self._current_error = discord.ClientException('Voice connection lost.')
                    self.stop()
                    return
                self._speak(discord.player.SpeakingState.voice)
                self.loops = 0
                self._start = time.perf_counter()

            play_audio(data, encode=not self.source.is_opus())
            self.loops += 1
            now = time.perf_counter()
            next_time = self._start + self.DELAY * self.loops
            diff = next_time - now
            # Jika timing tertinggal > 40ms (2 frame) akibat lag jaringan / read stall:
            # Reset clock reference agar tidak burst-send paket (kecepatan / chipmunk effect).
            if diff < -0.04:
                self.loops = 0
                self._start = now
                delay = self.DELAY
            else:
                delay = min(0.04, max(0, self.DELAY + diff))
            time.sleep(delay)

        if client.is_connected():
            try:
                self.send_silence()
            except Exception:
                pass

    discord.player.AudioPlayer._do_run = _steady_do_run
    discord.player.AudioPlayer._vita_patched = True


patch_audio_player()


def source_for(data: dict, volume: float | None = None) -> discord.PCMVolumeTransformer:
    if not isinstance(data, dict) or not data.get('url'):
        raise ValueError('Data track tidak valid atau tidak memiliki URL stream.')
    if volume is None or not (isinstance(volume, (int, float)) and math.isfinite(volume)):
        volume = get_default_volume()
    else:
        volume = max(0.0, min(float(volume), 2.0))
    pcm = discord.FFmpegPCMAudio(
        data['url'],
        before_options='-nostdin -analyzeduration 0 -probesize 32k -reconnect 1 -reconnect_streamed 1 -reconnect_on_network_error 1 -reconnect_on_http_error 4xx,5xx -reconnect_delay_max 5',
        options='-vn -threads 1'
    )
    buffered = None
    try:
        buffered = BufferedAudioSource(pcm)
        return discord.PCMVolumeTransformer(buffered, volume=volume)
    except Exception:
        if buffered is not None:
            try:
                buffered.cleanup()
            except Exception:
                pass
        else:
            try:
                pcm.cleanup()
            except Exception:
                pass
        raise


def _clean_channel_id(val: object) -> int | None:
    """Sanitasi channel ID menjadi integer positif non-boolean."""
    if val is None or isinstance(val, bool):
        return None
    try:
        cid = int(val)
        return cid if cid > 0 else None
    except (ValueError, TypeError):
        return None


def _check_same_voice(interaction: discord.Interaction) -> tuple[bool, str]:
    """Cek user di voice yang sama dengan bot; return (ok, pesan)."""
    guild = interaction.guild
    if not guild:
        return False, 'Hanya di server.'
    vc = guild.voice_client
    vc_channel_id = getattr(getattr(vc, 'channel', None), 'id', None)
    voice = getattr(interaction.user, 'voice', None)
    user_ch = getattr(voice, 'channel', None)
    if not vc or vc_channel_id is None:
        return False, 'Bot tidak ada di voice channel.'
    user_ch_id = getattr(user_ch, 'id', None)
    if not user_ch or user_ch_id != vc_channel_id:
        return False, 'Kamu harus di voice channel yang sama dengan bot.'
    return True, ''


def same_voice(interaction: discord.Interaction) -> bool:
    ok, _ = _check_same_voice(interaction)
    return ok


def _check_guild_only(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None


class SearchModal(discord.ui.Modal, title='Putar lagu'):
    query = discord.ui.TextInput(label='Judul atau URL YouTube Music', max_length=500)

    def __init__(self, bot: 'MusicBot'):
        super().__init__(timeout=60)
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        self.stop()
        voice = getattr(interaction.user, 'voice', None)
        if not interaction.guild or not voice or not voice.channel:
            return await interaction.response.send_message('Masuk ke voice channel dulu.', ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        vc = guild.voice_client
        vc_channel_id = getattr(getattr(vc, 'channel', None), 'id', None)
        if vc and not getattr(vc, 'is_connected', lambda: False)():
            vc_channel_id = None
        if not vc or vc_channel_id is None:
            try:
                perms = voice.channel.permissions_for(interaction.guild.me) if interaction.guild.me else None
                if perms is not None and (not getattr(perms, 'connect', True) or not getattr(perms, 'speak', True)):
                    return await interaction.followup.send('Bot butuh izin Connect + Speak di channel ini.', ephemeral=True)
                if vc:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass
                conn_res = voice.channel.connect(timeout=20, self_deaf=True)
                vc = await conn_res if hasattr(conn_res, '__await__') else conn_res
            except (asyncio.TimeoutError, TimeoutError):
                try:
                    cur = guild.voice_client
                    if cur:
                        await cur.disconnect(force=True)
                except Exception:
                    pass
                return await interaction.followup.send('Timeout masuk voice. Coba lagi.', ephemeral=True)
            except discord.ClientException:
                return await interaction.followup.send('Bot sudah dipakai di voice lain.', ephemeral=True)
            except Exception as exc:
                return await interaction.followup.send(f'Gagal masuk voice: {exc}', ephemeral=True)
        elif vc_channel_id != voice.channel.id:
            return await interaction.followup.send('Bot sedang dipakai di voice channel lain.', ephemeral=True)

        state = self.bot.states.setdefault(guild.id, QueueState())
        ch_id = getattr(interaction, 'channel_id', None) or getattr(getattr(interaction, 'channel', None), 'id', None)
        clean_cid = _clean_channel_id(ch_id)
        if clean_cid:
            async with state.lock:
                state.text_channel_id = clean_cid

        try:
            tracks = await extract_tracks(str(self.query), interaction.user.mention)
            if not await self.bot._enqueue_tracks(guild, tracks):
                should_idle = False
                async with state.lock:
                    if not state.current and not state.queue:
                        gen = state.generation
                        should_idle = True
                if should_idle:
                    self.bot._schedule_idle(guild, gen)
                return await interaction.followup.send(f'Antrian penuh (maks {MAX_QUEUE} lagu).', ephemeral=True)
            if len(tracks) == 1:
                msg = f'Ditambahkan: **{discord.utils.escape_markdown(tracks[0].title or "Tanpa Judul")}**'
            else:
                msg = f'Ditambahkan {len(tracks)} lagu dari playlist. Lagu pertama: **{discord.utils.escape_markdown(tracks[0].title or "Tanpa Judul")}**'
            await interaction.followup.send(msg, ephemeral=True)
            state = self.bot.states.get(guild.id)
            if state:
                await self.bot.refresh(state)
        except Exception as exc:
            log.warning('Pencarian gagal: %s', exc)
            await interaction.followup.send(f'Gagal memproses lagu: {exc}', ephemeral=True)
            state = self.bot.states.setdefault(guild.id, QueueState())
            should_idle = False
            async with state.lock:
                if not state.current and not state.queue:
                    gen = state.generation
                    should_idle = True
            if should_idle:
                self.bot._schedule_idle(guild, gen)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        self.stop()
        log.error('Search modal error: %s', error, exc_info=error)
        msg = f'Terjadi kesalahan saat memproses lagu: {error}'[:1900]
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass


class PlaylistView(discord.ui.View):
    def __init__(self, bot: 'MusicBot'):
        super().__init__(timeout=120)
        self.bot = bot

    @discord.ui.button(label='Tambah Lagu', emoji='➕', style=discord.ButtonStyle.primary, row=0)
    async def add_song(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SearchModal(self.bot))

    @discord.ui.button(label='Refresh', emoji='🔄', style=discord.ButtonStyle.secondary, row=0)
    async def refresh_playlist(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Hanya di server.', ephemeral=True)
        state = self.bot.states.setdefault(gid, QueueState())
        async with state.lock:
            try:
                tracks = list(state.queue)[:10]
                queue_len = len(state.queue)
            except RuntimeError:
                tracks = []
                queue_len = 0
            current_track = state.current
        header = f"**Sedang Diputar:** {discord.utils.escape_markdown(current_track.title or '')}\n\n" if current_track else ""
        if tracks:
            list_text = '\n'.join(f"{i}. {discord.utils.escape_markdown(t.title or '')} ({t.duration_str})" for i, t in enumerate(tracks, 1))
            more = f"\n*...dan {queue_len - 10} lagu lainnya*" if queue_len > 10 else ""
            msg = f"{header}**Antrian ({queue_len} lagu):**\n{list_text}{more}"
        else:
            msg = f"{header}Antrian berikutnya kosong."
        try:
            await interaction.edit_original_response(content=msg[:1900], view=self)
        except Exception:
            await interaction.followup.send(msg[:1900], view=self, ephemeral=True)

    @discord.ui.button(label='Kosongkan Antrian', emoji='🗑️', style=discord.ButtonStyle.danger, row=0)
    async def clear_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Hanya di server.', ephemeral=True)
        vc = interaction.guild.voice_client if interaction.guild else None
        vc_channel_id = getattr(getattr(vc, 'channel', None), 'id', None)
        user_vc = getattr(interaction.user, 'voice', None)
        user_ch = getattr(user_vc, 'channel', None)
        if not user_ch or (vc_channel_id is not None and user_ch.id != vc_channel_id):
            return await interaction.followup.send('Kamu harus di voice channel yang sama dengan bot.', ephemeral=True)
        state = self.bot.states.setdefault(gid, QueueState())
        async with state.lock:
            count = len(state.queue)
            state.queue.clear()
            should_schedule_idle = state.current is None and not (getattr(vc, 'is_playing', lambda: False)() or getattr(vc, 'is_paused', lambda: False)())
            gen = state.generation
        self.bot._save_persistent_queue()
        await self.bot.refresh(state)
        if should_schedule_idle:
            if vc and getattr(vc, 'is_connected', lambda: False)():
                self.bot._schedule_idle(interaction.guild, gen)
        await interaction.followup.send(f'Antrian berhasil dikosongkan ({count} lagu dihapus).', ephemeral=True)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        self.stop()

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        log.error('PlaylistView error: %s', error, exc_info=error)
        msg = f'Terjadi kesalahan: {error}'[:1900]
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass


AddSongView = PlaylistView


def _get_msg_id(msg) -> int | None:
    """Ekstrak ID pesan baik dari Message object maupun int/str."""
    if msg is None or isinstance(msg, bool):
        return None
    if isinstance(msg, int):
        return msg if msg > 0 else None
    msg_id = getattr(msg, 'id', None)
    if msg_id is not None:
        if isinstance(msg_id, bool):
            return None
        try:
            val = int(msg_id)
            return val if val > 0 else None
        except (ValueError, TypeError):
            return None
    try:
        val = int(msg)
        return val if val > 0 else None
    except (ValueError, TypeError):
        return None


class MusicPanel(discord.ui.View):
    def __init__(self, bot: 'MusicBot'):
        super().__init__(timeout=None)
        self.bot = bot

    async def guard(self, interaction: discord.Interaction, require_voice: bool = False) -> bool:
        voice = getattr(interaction.user, 'voice', None)
        guild = getattr(interaction, 'guild', None)
        gid = getattr(guild, 'id', None)
        if not guild or not gid or not voice or not getattr(voice, 'channel', None):
            if not interaction.response.is_done():
                await interaction.response.send_message('Masuk ke voice channel dulu.', ephemeral=True)
            else:
                await interaction.followup.send('Masuk ke voice channel dulu.', ephemeral=True)
            return False

        state = self.bot.states.setdefault(gid, QueueState())
        if interaction.message and state.message and _get_msg_id(state.message) != _get_msg_id(interaction.message):
            try:
                await interaction.message.delete()
            except Exception:
                pass
            msg = 'Panel ini sudah tidak aktif. Gunakan panel terbaru atau ketik /musik.'
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
            return False

        vc = interaction.guild.voice_client
        vc_channel_id = getattr(getattr(vc, 'channel', None), 'id', None)
        if vc and not getattr(vc, 'is_connected', lambda: False)():
            vc_channel_id = None
        if not vc or vc_channel_id is None:
            # Tombol non-playback (volume/shuffle/loop/playlist) jangan auto-connect (M10).
            if require_voice:
                pass
            else:
                if not interaction.response.is_done():
                    await interaction.response.send_message('Bot belum ada di voice. Putar lagu dulu via /play.', ephemeral=True)
                else:
                    await interaction.followup.send('Bot belum ada di voice. Putar lagu dulu via /play.', ephemeral=True)
                return False
            try:
                perms = voice.channel.permissions_for(interaction.guild.me) if interaction.guild.me else None
                if perms is not None and (not getattr(perms, 'connect', True) or not getattr(perms, 'speak', True)):
                    msg = 'Bot butuh izin Connect + Speak di channel ini.'
                    if not interaction.response.is_done():
                        await interaction.response.send_message(msg, ephemeral=True)
                    else:
                        await interaction.followup.send(msg, ephemeral=True)
                    return False
                if vc:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass
                if not interaction.response.is_done():
                    try:
                        await interaction.response.defer(ephemeral=True)
                    except Exception:
                        pass
                conn_res = voice.channel.connect(timeout=20, self_deaf=True)
                vc = await conn_res if hasattr(conn_res, '__await__') else conn_res
            except (asyncio.TimeoutError, TimeoutError):
                log.warning('Timeout connect voice dari panel')
                try:
                    cur = interaction.guild.voice_client
                    if cur:
                        await cur.disconnect(force=True)
                except Exception:
                    pass
                msg = 'Timeout masuk voice. Coba lagi.'
                if not interaction.response.is_done():
                    await interaction.response.send_message(msg, ephemeral=True)
                else:
                    await interaction.followup.send(msg, ephemeral=True)
                return False
            except discord.ClientException as exc:
                log.warning('ClientException connect voice: %s', exc)
                msg = 'Bot sudah dipakai di voice lain.'
                if not interaction.response.is_done():
                    await interaction.response.send_message(msg, ephemeral=True)
                else:
                    await interaction.followup.send(msg, ephemeral=True)
                return False
            except Exception as exc:
                log.exception('Gagal connect voice dari panel: %s', exc)
                if not interaction.response.is_done():
                    await interaction.response.send_message('Gagal masuk voice channel bot. Cek izin bot.', ephemeral=True)
                else:
                    await interaction.followup.send('Gagal masuk voice channel bot. Cek izin bot.', ephemeral=True)
                return False
        elif vc_channel_id != voice.channel.id:
            if not interaction.response.is_done():
                await interaction.response.send_message('Bot sedang dipakai di voice channel lain.', ephemeral=True)
            else:
                await interaction.followup.send('Bot sedang dipakai di voice channel lain.', ephemeral=True)
            return False

        raw_cid = getattr(interaction, 'channel_id', None) or getattr(getattr(interaction, 'channel', None), 'id', None)
        clean_cid = _clean_channel_id(raw_cid)
        async with state.lock:
            state.message = interaction.message
            if clean_cid:
                state.text_channel_id = clean_cid
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        log.error('Panel error on %s: %s', getattr(item, 'custom_id', item), error, exc_info=error)
        msg = f'Terjadi kesalahan: {error}'[:1900]
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass

    # ROW 0: Down, Back, Pause, Skip, Up
    @discord.ui.button(label='Down', emoji='🔉', style=discord.ButtonStyle.secondary, custom_id='music:down', row=0)
    async def down(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not await self.guard(interaction):
            return
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return
        state = self.bot.states.setdefault(gid, QueueState())
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_volume_time', 0.0) < 0.3:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum mengatur volume lagi.', ephemeral=True)
            state._last_volume_time = now
            cur_vol = state.volume
            target_vol = round(cur_vol - 0.1, 2)
        await self.bot.change_volume(interaction, target_vol)

    @discord.ui.button(label='Back', emoji='⏮️', style=discord.ButtonStyle.secondary, custom_id='music:back', row=0)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not await self.guard(interaction, require_voice=True):
            return
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return
        state = self.bot.states.setdefault(gid, QueueState())
        vc = interaction.guild.voice_client if interaction.guild else None
        vc_channel_id = getattr(getattr(vc, 'channel', None), 'id', None)
        user_vc = getattr(interaction.user, 'voice', None)
        user_ch = getattr(user_vc, 'channel', None)
        user_ch_id = getattr(user_ch, 'id', None)
        if not vc or vc_channel_id is None or not user_ch or user_ch_id != vc_channel_id:
            return await interaction.followup.send('Kamu harus di voice channel yang sama dengan bot.', ephemeral=True)
        # Semua mutasi di dalam lock; semua await di luar lock agar followup.send
        # yang lambat tidak memblokir advance()/enqueue.
        schedule_idle = False
        gen = 0
        replayed_current = False
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_back_time', 0.0) < 0.5:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum menekan back lagi.', ephemeral=True)
            state._last_back_time = now
            if not state.history and not state.current:
                had_prev = False
                if not (vc and (vc.is_playing() or vc.is_paused())) and not state.queue:
                    state.current = None
                    gen = state.generation
                    schedule_idle = True
            else:
                had_prev = True
                if state.history:
                    prev = state.history.pop()
                    if state.current:
                        state.queue.appendleft(state.current)
                    state.queue.appendleft(prev)
                    state.current = None
                elif state.current:
                    # Riwayat kosong: yang bisa "diputar sebelumnya" hanya track
                    # saat ini, diputar ulang dari awal.
                    state.queue.appendleft(state.current)
                    state.current = None
                    replayed_current = True
        if not had_prev:
            if schedule_idle:
                self.bot._schedule_idle(interaction.guild, gen)
            return await interaction.followup.send('Tidak ada riwayat lagu sebelumnya.', ephemeral=True)
        await self.bot._stop_player(interaction.guild)
        await self.bot.advance(interaction.guild)
        if replayed_current:
            await interaction.followup.send('Riwayat kosong; lagu saat ini diputar ulang dari awal.', ephemeral=True)
        else:
            await interaction.followup.send('Memutar lagu sebelumnya.', ephemeral=True)

    @discord.ui.button(label='Pause', emoji='⏸️', style=discord.ButtonStyle.secondary, custom_id='music:pause', row=0)
    async def pause(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not await self.guard(interaction, require_voice=True):
            return
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return
        state = self.bot.states.setdefault(gid, QueueState())
        vc = interaction.guild.voice_client if interaction.guild else None
        vc_channel_id = getattr(getattr(vc, 'channel', None), 'id', None)
        user_vc = getattr(interaction.user, 'voice', None)
        user_ch = getattr(user_vc, 'channel', None)
        user_ch_id = getattr(user_ch, 'id', None)
        if not vc or vc_channel_id is None or not user_ch or user_ch_id != vc_channel_id:
            return await interaction.followup.send('Kamu harus di voice channel yang sama dengan bot.', ephemeral=True)
        if not vc:
            return await interaction.followup.send('Bot tidak ada di voice channel.', ephemeral=True)
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_pause_time', 0.0) < 0.5:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum menekan pause/resume lagi.', ephemeral=True)
            state._last_pause_time = now
        if vc.is_playing():
            vc.pause()
            text = 'Dijeda.'
        elif vc.is_paused():
            async with state.lock:
                state.consecutive_playback_errors = 0
            vc.resume()
            text = 'Dilanjutkan.'
        else:
            has_queue = False
            async with state.lock:
                if state.queue or state.current is not None:
                    has_queue = True
                    state.consecutive_playback_errors = 0
            if has_queue:
                await self.bot.advance(interaction.guild)
                text = self.bot._resume_result_text(vc, state)
            else:
                text = 'Tidak ada lagu aktif atau antrian kosong.'
                if not (vc and (vc.is_playing() or vc.is_paused())):
                    async with state.lock:
                        if not state.queue and state.current is None:
                            self.bot._schedule_idle(interaction.guild, state.generation)
        await interaction.followup.send(text, ephemeral=True)
        await self.bot.refresh(state)

    @discord.ui.button(label='Skip', emoji='⏭️', style=discord.ButtonStyle.secondary, custom_id='music:skip', row=0)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not await self.guard(interaction, require_voice=True):
            return
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return
        state = self.bot.states.setdefault(gid, QueueState())
        vc = interaction.guild.voice_client if interaction.guild else None
        vc_channel_id = getattr(getattr(vc, 'channel', None), 'id', None)
        user_vc = getattr(interaction.user, 'voice', None)
        user_ch = getattr(user_vc, 'channel', None)
        user_ch_id = getattr(user_ch, 'id', None)
        if not vc or vc_channel_id is None or not user_ch or user_ch_id != vc_channel_id:
            return await interaction.followup.send('Kamu harus di voice channel yang sama dengan bot.', ephemeral=True)
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_skip_time', 0.0) < 0.5:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum menekan skip lagi.', ephemeral=True)
            state._last_skip_time = now
        if vc and (vc.is_playing() or vc.is_paused()):
            await self.bot._stop_player(interaction.guild)
            async with state.lock:
                if state.current:
                    _retire_skipped(state, state.current)
                    state.current = None
            await self.bot.advance(interaction.guild)
            if not (vc and (vc.is_playing() or vc.is_paused())):
                async with state.lock:
                    if not state.queue and not state.current and state._advancing == 0:
                        self.bot._schedule_idle(interaction.guild, state.generation)
            text = 'Dilewati.'
        else:
            # M4: belum ada audio yang berputar tetapi advance() sedang
            # mengekstraksi. Rekam permintaan skip; advance() yang sedang jalan
            # akan membuang track itu alih-alih memutarnya.
            skip_recorded = False
            advance_queue = False
            async with state.lock:
                if state._advancing > 0:
                    state._skip_pending = True
                    skip_recorded = True
                elif state.queue:
                    state.consecutive_playback_errors = 0
                    if state.current:
                        _retire_skipped(state, state.current)
                        state.current = None
                    else:
                        _skip_queue_head(state)
                    advance_queue = True
                elif not (vc and (vc.is_playing() or vc.is_paused())):
                    state.current = None
                    self.bot._schedule_idle(interaction.guild, state.generation)
            if skip_recorded:
                text = 'Dilewati.'
            elif advance_queue:
                await self.bot.advance(interaction.guild)
                if not (vc and (vc.is_playing() or vc.is_paused())):
                    async with state.lock:
                        if not state.queue and not state.current and state._advancing == 0:
                            self.bot._schedule_idle(interaction.guild, state.generation)
                text = 'Memutar lagu berikutnya dari antrian.'
            else:
                text = 'Tidak ada lagu aktif.'
        await interaction.followup.send(text, ephemeral=True)

    @discord.ui.button(label='Up', emoji='🔊', style=discord.ButtonStyle.secondary, custom_id='music:up', row=0)
    async def up(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not await self.guard(interaction):
            return
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return
        state = self.bot.states.setdefault(gid, QueueState())
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_volume_time', 0.0) < 0.3:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum mengatur volume lagi.', ephemeral=True)
            state._last_volume_time = now
            cur_vol = state.volume
            target_vol = round(cur_vol + 0.1, 2)
        await self.bot.change_volume(interaction, target_vol)

    # ROW 1: Shuffle, Loop, Stop, AutoPlay, Playlist
    @discord.ui.button(label='Shuffle', emoji='🔀', style=discord.ButtonStyle.secondary, custom_id='music:shuffle', row=1)
    async def shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not await self.guard(interaction):
            return
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return
        state = self.bot.states.setdefault(gid, QueueState())
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_shuffle_time', 0.0) < 0.5:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum mengacak antrian lagi.', ephemeral=True)
            state._last_shuffle_time = now
            if len(state.queue) < 2:
                too_few = True
            else:
                too_few = False
                items = list(state.queue)
                random.shuffle(items)
                for idx, itm in enumerate(items):
                    state.queue[idx] = itm
            shuffled_len = len(state.queue)
        if not too_few:
            self.bot._save_persistent_queue()
            self.bot._schedule_prefetch(interaction.guild, state)
        if too_few:
            # await di luar lock (lihat catatan di back()).
            return await interaction.followup.send('Antrian kurang dari 2 lagu untuk diacak.', ephemeral=True)
        await interaction.followup.send(f'Antrian berhasil diacak ({shuffled_len} lagu).', ephemeral=True)
        await self.bot.refresh(state)

    @discord.ui.button(label='Loop', emoji='🔁', style=discord.ButtonStyle.secondary, custom_id='music:loop', row=1)
    async def loop(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not await self.guard(interaction):
            return
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return
        state = self.bot.states.setdefault(gid, QueueState())
        cycle = {'off': 'track', 'track': 'queue', 'queue': 'off'}
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_loop_time', 0.0) < 0.3:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum mengganti mode loop lagi.', ephemeral=True)
            state._last_loop_time = now
            state.loop_mode = cycle.get(state.loop_mode, 'off')
            loop_mode = state.loop_mode
        self.bot._save_persistent_queue()
        mode_text = {'track': 'Ulang Lagu Ini (Track)', 'queue': 'Ulang Seluruh Antrian (Queue)', 'off': 'Mati (Off)'}
        await interaction.followup.send(f'Mode Loop: **{mode_text[loop_mode]}**', ephemeral=True)
        await self.bot.refresh(state)

    @discord.ui.button(label='Stop', emoji='⏹️', style=discord.ButtonStyle.secondary, custom_id='music:stop', row=1)
    async def button_stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        vc = interaction.guild.voice_client if interaction.guild else None
        if vc and getattr(vc, 'is_connected', lambda: False)() and not await self.guard(interaction):
            return
        if interaction.guild:
            await self.bot.quit_voice(interaction.guild, clear_queue=True)
        await interaction.followup.send('Berhenti, antrian direset, dan keluar voice.', ephemeral=True)

    @discord.ui.button(label='AutoPlay', emoji='🔄', style=discord.ButtonStyle.secondary, custom_id='music:autoplay', row=1)
    async def autoplay(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not await self.guard(interaction):
            return
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return
        state = self.bot.states.setdefault(gid, QueueState())
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_autoplay_time', 0.0) < 0.3:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum mengganti AutoPlay lagi.', ephemeral=True)
            state._last_autoplay_time = now
            state.autoplay = not state.autoplay
            state.autoplay_candidates.clear()
            autoplay_on = state.autoplay
        self.bot._save_persistent_queue()
        status = 'Aktif' if autoplay_on else 'Nonaktif'
        await interaction.followup.send(f'AutoPlay sekarang: **{status}**', ephemeral=True)
        if autoplay_on:
            self.bot._schedule_prefetch(interaction.guild, state)
            vc = interaction.guild.voice_client if interaction.guild else None
            if vc and getattr(vc, 'is_connected', lambda: False)() and not (getattr(vc, 'is_playing', lambda: False)() or getattr(vc, 'is_paused', lambda: False)()):
                await self.bot.advance(interaction.guild)
        await self.bot.refresh(state)

    @discord.ui.button(label='Playlist', emoji='🎵', style=discord.ButtonStyle.secondary, custom_id='music:playlist', row=1)
    async def playlist(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return
        state = self.bot.states.setdefault(gid, QueueState())
        async with state.lock:
            empty = not state.queue and not state.current
        if empty:
            return await interaction.response.send_modal(SearchModal(self.bot))

        await interaction.response.defer(ephemeral=True)
        if not await self.guard(interaction):
            return
        async with state.lock:
            try:
                tracks = list(state.queue)[:10]
                queue_len = len(state.queue)
            except RuntimeError:
                tracks = []
                queue_len = 0
            current_track = state.current
        header = f"**Sedang Diputar:** {discord.utils.escape_markdown(current_track.title or '')}\n\n" if current_track else ""
        if tracks:
            list_text = '\n'.join(f"{i}. {discord.utils.escape_markdown(t.title or '')} ({t.duration_str})" for i, t in enumerate(tracks, 1))
            more = f"\n*...dan {queue_len - 10} lagu lainnya*" if queue_len > 10 else ""
            msg = f"{header}**Antrian ({queue_len} lagu):**\n{list_text}{more}"
        else:
            msg = f"{header}Antrian berikutnya kosong."
        view = PlaylistView(self.bot)
        await interaction.followup.send(msg[:1900], view=view, ephemeral=True)


class MusicBot(discord.Client):
    def __init__(self):
        try:
            if not discord.opus.is_loaded():
                try:
                    discord.opus.load_opus('libopus.so.0')
                except OSError:
                    # _load_default() menelan exception dan mengembalikan False
                    # alih-alih raise; periksa return-nya agar kegagalan libopus
                    # terdeteksi di sini, bukan nanti saat vc.play().
                    if not discord.opus._load_default():
                        raise SystemExit('libopus tidak ditemukan. Install libopus0.')
            if not discord.opus.is_loaded():
                raise SystemExit('libopus tidak ditemukan. Install libopus0.')
        except SystemExit:
            raise
        except Exception as exc:
            log.critical('libopus tidak tersedia, voice tidak bisa jalan: %s', exc)
            raise SystemExit('libopus tidak ditemukan. Install libopus0.') from exc
        # Hanya event yang benar-benar dipakai. Intents.default() ikut mengirim
        # SEMUA pesan, typing, reaksi, invite, dst. dari tiap channel: CPU parse
        # + bandwidth gateway terbuang di STB. Slash command & tombol datang
        # sebagai interaction (tidak butuh intent); dm_messages untuk balasan DM.
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        intents.dm_messages = True
        # Judul lagu (dari YouTube) dan teks lain ikut dikirim ke channel; jangan
        # biarkan "@everyone"/"@here"/mention di dalamnya mem-ping siapa pun.
        # max_messages=None: bot tidak pernah membaca cache pesan (panel disimpan
        # sebagai objek/ID sendiri), jadi cache 1000 pesan hanya memakan RAM.
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none(),
                         max_messages=None)
        self._background_tasks: set[asyncio.Task] = set()
        self._exporter_task: asyncio.Task | None = None
        self._afk_watchdog_task: asyncio.Task | None = None
        self._panel_view: MusicPanel | None = None
        self._synced_guilds: set[int] = set()
        self.tree = discord.app_commands.CommandTree(self)
        self.tree.on_error = self.on_tree_error
        self.states: dict[int, QueueState] = {}
        self.tree.command(name='musik', description='Tampilkan panel musik interaktif dan panggil bot')(self.summon)
        self.tree.command(name='play', description='Putar lagu atau cari di YouTube')(self.cmd_play)
        self.tree.command(name='skip', description='Lewati lagu yang sedang diputar')(self.cmd_skip)
        self.tree.command(name='back', description='Putar lagu sebelumnya')(self.cmd_back)
        self.tree.command(name='stop', description='Hentikan musik dan keluar dari voice')(self.cmd_stop)
        self.tree.command(name='quit', description='Keluarkan bot dari voice channel, reset antrian, dan bersihkan cache')(self.cmd_quit)
        self.tree.command(name='antrian', description='Tampilkan daftar antrian lagu')(self.cmd_queue)
        self.tree.command(name='pause', description='Jeda atau lanjutkan pemutaran')(self.cmd_pause)
        self.tree.command(name='volume', description='Atur tingkat volume lagu (0–200%)')(self.cmd_volume)
        self.tree.command(name='shuffle', description='Acak daftar antrian lagu')(self.cmd_shuffle)
        self.tree.command(name='loop', description='Atur mode pengulangan (off, track, queue)')(self.cmd_loop)
        self.tree.command(name='autoplay', description='Aktifkan atau nonaktifkan putar otomatis (AutoPlay)')(self.cmd_autoplay)
        self.tree.command(name='help', description='Tampilkan daftar perintah dan cara pakai bot')(self.cmd_help)
        self._queue_state_file: str | None = None
        self._dm_cooldowns: dict[int, float] = {}
        self._queue_write_lock: threading.Lock = threading.Lock()
        self._queue_seq: int = 0
        self._queue_last_seq: int = 0
        self._queue_restored: bool = False
        # O2: hash payload terakhir yang BENAR-BENAR tertulis ke disk + flag
        # suksesnya. _save_persistent_queue dipanggil dari banyak call site yang
        # sering beruntun dengan isi identik (stop_player -> advance commit);
        # payload sama = disk sudah benar, jangan tulis ulang (hemat eMMC).
        self._queue_last_hash: str | None = None
        self._queue_write_ok: bool = False

    def _track_background_task(self, task: asyncio.Task) -> asyncio.Task:
        self._background_tasks.add(task)
        def _on_done(t: asyncio.Task) -> None:
            self._background_tasks.discard(t)
            try:
                if not t.cancelled():
                    exc = t.exception()
                    if exc:
                        log.debug('Background task exception: %s', exc)
            except Exception:
                pass
        task.add_done_callback(_on_done)
        return task

    def _save_persistent_queue(self) -> None:
        path = getattr(self, '_queue_state_file', None) or _persistent_queue_file()
        try:
            payload = {}
            for gid, st in list(self.states.items()):
                curr = _track_to_dict(st.current) if getattr(st, 'current', None) else None
                try:
                    q_snap = list(getattr(st, 'queue', []))
                except RuntimeError:
                    q_snap = []
                q = [_track_to_dict(t) for t in q_snap]
                has_settings = (
                    getattr(st, 'volume', get_default_volume()) != get_default_volume()
                    or getattr(st, 'loop_mode', 'off') != 'off'
                    or bool(getattr(st, 'autoplay', False))
                )
                if curr or q or has_settings:
                    g_entry = {
                        'current': curr,
                        'queue': q,
                        'volume': getattr(st, 'volume', get_default_volume()),
                        'loop_mode': getattr(st, 'loop_mode', 'off'),
                        'autoplay': getattr(st, 'autoplay', False),
                    }
                    msg = getattr(st, 'message', None)
                    msg_id = getattr(msg, 'id', msg if isinstance(msg, int) and not isinstance(msg, bool) else None)
                    if msg_id is not None:
                        g_entry['panel_message_id'] = msg_id
                    ch_id = getattr(getattr(msg, 'channel', None), 'id', None) or getattr(st, 'text_channel_id', None)
                    if ch_id is not None and not isinstance(ch_id, bool):
                        try:
                            ch_id_int = int(ch_id)
                            if ch_id_int > 0:
                                g_entry['text_channel_id'] = ch_id_int
                        except (ValueError, TypeError):
                            pass
                    payload[str(gid)] = g_entry
            self._queue_seq = getattr(self, '_queue_seq', 0) + 1
            seq = self._queue_seq
            body = json.dumps(payload)
            pending_hash = hashlib.sha256(body.encode('utf-8')).hexdigest()
            # O2: isi identik dengan tulisan sukses terakhir -> disk sudah benar.
            if pending_hash == getattr(self, '_queue_last_hash', None) and getattr(self, '_queue_write_ok', False):
                return None
            self._queue_write_ok = False

            def _write_file():
                lock = getattr(self, '_queue_write_lock', None)
                if lock is None:
                    lock = threading.Lock()
                    self._queue_write_lock = lock
                if not payload:
                    with lock:
                        if seq < getattr(self, '_queue_last_seq', 0):
                            return
                        self._queue_last_seq = seq
                        removed = True
                        if os.path.exists(path):
                            try:
                                os.remove(path)
                            except Exception:
                                removed = False
                    if removed:
                        self._queue_last_hash = pending_hash
                        self._queue_write_ok = True
                    return

                try:
                    with lock:
                        if seq < getattr(self, '_queue_last_seq', 0):
                            return
                    _dir = os.path.dirname(path)
                    if _dir:
                        os.makedirs(_dir, exist_ok=True)
                    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
                    try:
                        with open(tmp_path, 'w', encoding='utf-8') as f:
                            f.write(body)
                        # Hanya dibaca bot sendiri saat restore.
                        os.chmod(tmp_path, 0o600)
                        with lock:
                            if seq >= getattr(self, '_queue_last_seq', 0):
                                self._queue_last_seq = seq
                                os.replace(tmp_path, path)
                                self._queue_last_hash = pending_hash
                                self._queue_write_ok = True
                    finally:
                        if os.path.exists(tmp_path):
                            try:
                                os.remove(tmp_path)
                            except Exception:
                                pass
                except Exception as exc:
                    log.debug('Gagal menulis persistent queue: %s', exc)

            try:
                loop = asyncio.get_running_loop()
                fut = loop.run_in_executor(None, _write_file)
                return fut
            except RuntimeError:
                _write_file()
                return None
        except Exception as exc:
            log.debug('Gagal menyimpan persistent queue: %s', exc)

    def _restore_persistent_queue(self) -> None:
        path = getattr(self, '_queue_state_file', None) or _persistent_queue_file()
        if not os.path.exists(path):
            return
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as exc:
            log.warning('Gagal membaca persistent queue (rusak/tidak valid): %s', exc)
            try:
                os.remove(path)
            except Exception:
                pass
            return

        try:
            os.remove(path)
        except Exception:
            pass
        # File dihapus di luar jalur penulis -> invalidasi cache hash (O2) agar
        # save berikutnya tidak salah menganggap disk sudah sinkron.
        self._queue_last_hash = None
        self._queue_write_ok = False

        if not isinstance(data, dict):
            log.warning('Data persistent queue bukan format dict, dilewati.')
            return

        restored_guilds = 0
        for gid_str, g_data in data.items():
            try:
                gid = int(gid_str)
            except (ValueError, TypeError):
                continue
            if not isinstance(g_data, dict):
                continue
            state = self.states.setdefault(gid, QueueState())
            has_restored = False
            queue_data = g_data.get('queue', [])
            if isinstance(queue_data, list) and not state.queue:
                for item in queue_data[:MAX_QUEUE]:
                    track = _dict_to_track(item)
                    if track:
                        state.queue.append(track)
                        has_restored = True
                        if len(state.queue) >= MAX_QUEUE:
                            break
            # Lagu yang sedang diputar saat restart masuk ke KEPALA antrean, bukan
            # state.current: setelah restart tidak ada yang berputar, dan current
            # basi dibuang ke history oleh /play (_enqueue_tracks) maupun /pause
            # sehingga lagu itu tidak pernah dilanjutkan.
            curr_data = g_data.get('current')
            if curr_data and isinstance(curr_data, dict) and state.current is None:
                track = _dict_to_track(curr_data)
                if track:
                    state.queue.appendleft(track)
                    while len(state.queue) > MAX_QUEUE:
                        state.queue.pop()
                    has_restored = True
            panel_message_id = g_data.get('panel_message_id')
            if panel_message_id is not None and not isinstance(panel_message_id, bool) and state.message is None:
                try:
                    p_id = int(panel_message_id)
                    if p_id > 0:
                        state.message = p_id
                except (ValueError, TypeError):
                    pass
            text_channel_id = g_data.get('text_channel_id')
            if text_channel_id is not None and not isinstance(text_channel_id, bool) and getattr(state, 'text_channel_id', None) is None:
                try:
                    c_id = int(text_channel_id)
                    if c_id > 0:
                        state.text_channel_id = c_id
                except (ValueError, TypeError):
                    pass
            if 'volume' in g_data:
                try:
                    vol = float(g_data['volume'])
                    if math.isfinite(vol):
                        state.volume = round(max(0.0, min(vol, 2.0)), 2)
                        has_restored = True
                except (ValueError, TypeError):
                    pass
            if 'loop_mode' in g_data:
                loop_mode = str(g_data['loop_mode']).lower()
                if loop_mode in {'off', 'track', 'queue'}:
                    state.loop_mode = loop_mode
                    has_restored = True
            if 'autoplay' in g_data:
                state.autoplay = bool(g_data['autoplay'])
                has_restored = True
            if has_restored:
                restored_guilds += 1
        if restored_guilds > 0:
            log.info('Persistent queue berhasil dipulihkan untuk %d guild.', restored_guilds)
            self._save_persistent_queue()

    async def _stop_player(self, guild: discord.Guild) -> None:
        """Hentikan player + bump generation agar after() basi tidak fire (C7)."""
        guild_id = getattr(guild, 'id', None)
        state = self.states.get(guild_id) if guild_id else None
        vc = getattr(guild, 'voice_client', None)
        was_playing = bool(vc and (vc.is_playing() or vc.is_paused()))
        if state:
            async with state.lock:
                state.generation += 1
                state._skip_armed = was_playing
                state.consecutive_playback_errors = 0
                if state.announce_task and not state.announce_task.done():
                    state.announce_task.cancel()
                state.announce_task = None
        if was_playing:
            try:
                vc.stop()
            except Exception:
                pass
        self._save_persistent_queue()

    async def _enqueue_tracks(self, guild: discord.Guild, tracks: list[Track]) -> bool:
        """Tambah track dengan cap total; return False bila penuh."""
        gid = getattr(guild, 'id', None)
        if not gid:
            return False
        state = self.states.setdefault(gid, QueueState())
        async with state.lock:
            if len(state.queue) + len(tracks) > MAX_QUEUE:
                return False
            state.queue.extend(tracks)
            state.consecutive_playback_errors = 0
            # Lagu pilihan user = seed baru; kandidat Mix lama sudah tidak relevan.
            state.autoplay_candidates.clear()
            vc = guild.voice_client
            playing = bool(vc and (vc.is_playing() or vc.is_paused()))
            advancing = getattr(state, '_advancing', 0) > 0
            # Keputusan memutar ditentukan oleh kondisi voice client nyata, bukan
            # hanya state.current. Kalau tidak ada yang benar-benar berputar dan
            # tidak sedang dalam proses advance, state.current dianggap basi (mis. sisa track
            # yang gagal diputar atau koneksi voice putus diam-diam) agar antrian tidak macet.
            if not playing and not advancing and state.current is not None:
                if vc is None or not getattr(vc, 'is_connected', lambda: False)():
                    # ponytail: pointer identity t is state.current cegah track loss (Scenario 150 & 277).
                    # Validasi getattr(t, 'url', None) tidak mendrop duplicate track sah di antrean.
                    if not any(t is state.current for t in state.queue):
                        state.queue.appendleft(state.current)
                    state.current = None
                else:
                    state.history.append(state.current)
                    if len(state.history) > 20:
                        state.history.popleft()
                    state.current = None
            need_advance = not playing and not advancing
        self._save_persistent_queue()
        if playing:
            self._schedule_prefetch(guild, state)
        if need_advance and vc and not vc.is_playing() and not vc.is_paused():
            await self.advance(guild)
        return True

    async def on_interaction(self, interaction: discord.Interaction):
        name = None
        custom_id = None
        if hasattr(interaction, 'data') and isinstance(interaction.data, dict):
            name = interaction.data.get('name')
            custom_id = interaction.data.get('custom_id')
        log.debug('Interaction: type=%s name=%s custom_id=%s user=%s guild=%s',
                 getattr(interaction.type, 'name', interaction.type),
                 name, custom_id, interaction.user, getattr(interaction.guild, 'name', None))

    async def on_tree_error(self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
        log.error('CommandTree error: %s', error, exc_info=error)
        msg = f'Terjadi kesalahan saat memproses perintah: {error}'[:1900]
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass

    async def _sync_guild(self, guild) -> None:
        gid = getattr(guild, 'id', None)
        if gid in self._synced_guilds:
            return
        self._synced_guilds.add(gid)
        self.tree.copy_global_to(guild=guild)
        try:
            await self.tree.sync(guild=guild)
        except discord.Forbidden as exc:
            self._synced_guilds.discard(gid)
            log.error('Gagal sync ke %s: Missing Access %s', gid, exc)
            return
        except discord.HTTPException as exc:
            if getattr(exc, 'status', None) == 429:
                await asyncio.sleep(2)
                try:
                    await self.tree.sync(guild=guild)
                except Exception as exc2:
                    self._synced_guilds.discard(gid)
                    log.warning('Retry sync %s gagal: %s', gid, exc2)
                    return
            else:
                self._synced_guilds.discard(gid)
                log.exception('Gagal sync ke %s', gid)
                return
        except Exception:
            self._synced_guilds.discard(gid)
            log.exception('Gagal sync ke %s', gid)
            return
        log.info('Slash commands tersinkron ke server: %s (%s)', getattr(guild, 'name', gid), gid)

    async def setup_hook(self):
        self._register_signals()
        self._panel_view = MusicPanel(self)
        self.add_view(self._panel_view)
        try:
            self._exporter_task = asyncio.get_running_loop().create_task(self._state_exporter_loop())
        except RuntimeError:
            pass
        guild_id = os.getenv('DISCORD_GUILD_ID')
        if guild_id:
            if not guild_id.isdigit():
                log.error('DISCORD_GUILD_ID tidak valid: %r', guild_id)
            else:
                await self._sync_guild(discord.Object(id=int(guild_id)))

    async def _state_exporter_loop(self):
        try:
            await self.wait_until_ready()
            while not self.is_closed() and not getattr(self, '_stopping', False):
                try:
                    if getattr(self, '_stopping', False):
                        break
                    # Di thread loop, bukan to_thread: dump_runtime_state membaca
                    # struktur internal discord.py (guilds, voice states) yang
                    # dimutasi loop; penulisan berkas sudah di-offload ke executor.
                    dump_runtime_state(self)
                except Exception as exc:
                    log.debug('Gagal menulis state runtime: %s', exc)
                await asyncio.sleep(30)
        except (asyncio.CancelledError, RuntimeError):
            pass

    async def on_ready(self):
        if not getattr(self, '_queue_restored', False):
            self._queue_restored = True
            self._restore_persistent_queue()
        # Watchdog AFK: sapu room kosong yang event voice_state_update-nya
        # terlewat (mis. manusia terakhir keluar saat bot masih connecting).
        if self._afk_watchdog_task is None or self._afk_watchdog_task.done():
            try:
                self._afk_watchdog_task = asyncio.get_running_loop().create_task(self._afk_watchdog())
            except RuntimeError:
                self._afk_watchdog_task = None
        dump_runtime_state(self)
        guild_list = [f'{getattr(g, "name", "unknown")} ({getattr(g, "id", None)})' for g in self.guilds]
        log.info('Bot login sebagai %s (ID: %s). Terhubung ke %d server: %s',
                 self.user, getattr(self.user, 'id', None), len(self.guilds),
                 ', '.join(guild_list) if guild_list else 'Belum ada server')

        # Sinkronkan command guild yang belum tersinkron (sekali per guild, C8).
        for guild in self.guilds:
            gid = getattr(guild, 'id', None)
            if gid and gid not in self._synced_guilds:
                await self._sync_guild(guild)
                await asyncio.sleep(1)

    async def on_resumed(self):
        dump_runtime_state(self)

    async def on_guild_join(self, guild: discord.Guild):
        dump_runtime_state(self)
        await self._sync_guild(guild)

    async def on_guild_remove(self, guild: discord.Guild):
        gid = getattr(guild, 'id', None)
        if hasattr(self, '_synced_guilds') and isinstance(self._synced_guilds, set):
            self._synced_guilds.discard(gid)
        try:
            await self.quit_voice(guild, clear_queue=True)
        except Exception:
            pass
        state = self.states.pop(gid, None) if gid is not None else None
        if state:
            for task in (state.idle_task, state.empty_task, state.afk_task, state.refresh_task, state.announce_task,
                         state.prefetch_task):
                if task and not task.done():
                    task.cancel()
            state.idle_task = state.empty_task = state.afk_task = state.refresh_task = state.announce_task = None
            state.prefetch_task = state.prefetch_job = state.prefetch_track = None
            state.afk_paused = False
        self._save_persistent_queue()
        dump_runtime_state(self)

    async def on_message(self, message: discord.Message):
        if getattr(message.author, 'bot', False) or message.guild is not None:
            return
        bot_id = getattr(self.user, 'id', None)
        if not bot_id:
            return
        author_id = getattr(message.author, 'id', None)
        if not author_id:
            return
        now = time.monotonic()
        last = self._dm_cooldowns.get(author_id, 0.0)
        if now - last < 5.0:
            return
        self._dm_cooldowns[author_id] = now
        if len(self._dm_cooldowns) > 256:
            self._dm_cooldowns = {uid: t for uid, t in self._dm_cooldowns.items() if now - t < 30.0}

        invite_url = (
            f'https://discord.com/oauth2/authorize?client_id={bot_id}'
            '&permissions=277028595712&scope=bot%20applications.commands'
        )
        reply_text = (
            'Halo! Bot musik tidak bisa masuk server secara otomatis lewat link invite server.\n'
            f'Silakan undang saya ke server kamu menggunakan link berikut:\n{invite_url}\n\n'
            'Setelah bot masuk, ketik `/musik` di text channel untuk memanggil panel kontrol.'
        )
        try:
            await message.reply(reply_text, mention_author=False)
        except Exception as exc:
            log.warning('Gagal membalas DM user %s: %s', message.author, exc)

    def _register_signals(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, lambda s=sig: self._handle_signal(s))
            except (NotImplementedError, RuntimeError, ValueError, AttributeError):
                pass

    def _handle_signal(self, sig: int) -> None:
        signame = signal.Signals(sig).name if hasattr(signal, 'Signals') else str(sig)
        log.info('Menerima sinyal %s, menjadwalkan graceful shutdown...', signame)
        if getattr(self, '_stopping', False):
            return
        self._stopping = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = getattr(self, 'loop', None)
        if loop and not loop.is_closed():
            self._close_task = loop.create_task(self.close())

    async def _safe_delete_msg(self, msg, channel: discord.abc.Messageable | None = None, guild: discord.Guild | None = None) -> None:
        """Hapus pesan Discord secara aman dan idempoten.

        Mendukung Message object dan fallback PartialMessage bila hanya tersisa ID.
        Menoleransi NotFound, Forbidden, HTTPException.
        """
        if msg is None:
            return
        if hasattr(msg, 'delete') and callable(msg.delete):
            try:
                res = msg.delete()
                if hasattr(res, '__await__'):
                    await res
                return
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                log.debug('Gagal menghapus pesan: %s', exc)
                return
            except Exception:
                log.debug('Gagal menghapus pesan (unexpected)', exc_info=True)
                return

        # Fallback bila pesan hanya berupa ID (misal int/str setelah restart atau obj tanpa delete)
        target_channel = getattr(msg, 'channel', None) or channel
        if not target_channel and guild and hasattr(guild, 'get_channel'):
            ch_id = getattr(msg, 'channel_id', None)
            if not ch_id and hasattr(self, 'states'):
                st = self.states.get(getattr(guild, 'id', None))
                if st:
                    ch_id = getattr(st, 'text_channel_id', None)
                    if not ch_id and getattr(st, 'message', None):
                        ch_id = getattr(getattr(st.message, 'channel', None), 'id', None)
                    if not target_channel and getattr(st, 'message', None):
                        target_channel = getattr(st.message, 'channel', None)
            if ch_id and not target_channel:
                try:
                    clean_cid = _clean_channel_id(ch_id)
                    if clean_cid:
                        target_channel = guild.get_channel(clean_cid)
                except (ValueError, TypeError):
                    pass
        if not target_channel and hasattr(self, 'get_channel'):
            ch_id = getattr(msg, 'channel_id', None)
            if not ch_id and hasattr(self, 'states') and guild:
                st = self.states.get(getattr(guild, 'id', None))
                if st:
                    ch_id = getattr(st, 'text_channel_id', None)
            if ch_id:
                try:
                    clean_cid = _clean_channel_id(ch_id)
                    if clean_cid:
                        target_channel = self.get_channel(clean_cid)
                except (ValueError, TypeError):
                    pass
        if not target_channel and guild and hasattr(guild, 'text_channels') and guild.text_channels:
            target_channel = guild.text_channels[0]

        msg_id_int = _get_msg_id(msg)
        if target_channel and hasattr(target_channel, 'get_partial_message') and msg_id_int is not None:
            try:
                partial = target_channel.get_partial_message(msg_id_int)
                if hasattr(partial, 'delete') and callable(partial.delete):
                    res = partial.delete()
                    if hasattr(res, '__await__'):
                        await res
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                log.debug('Gagal menghapus partial message: %s', exc)
            except Exception:
                log.debug('Gagal menghapus partial message (unexpected)', exc_info=True)

    async def _delete_all_panels(self) -> None:
        """Hapus semua pesan panel agar chat bersih saat bot mati.

        Dipanggil dari close() selagi koneksi HTTP masih hidup —
        super().close() menutup http/ws setelahnya.
        """
        targets = []
        for gid, st in list(self.states.items()):
            if getattr(st, 'message', None) is not None:
                targets.append((gid, st.message))
            if getattr(st, 'now_message', None) is not None:
                targets.append((gid, st.now_message))
        if not targets:
            return

        async def _del(gid: int, msg) -> None:
            state = self.states.get(gid)
            guild = self.get_guild(gid) if hasattr(self, 'get_guild') else None
            ch = getattr(msg, 'channel', None)
            if not ch and state and getattr(state, 'text_channel_id', None) and guild and hasattr(guild, 'get_channel'):
                ch = guild.get_channel(state.text_channel_id)
            if not ch and state and getattr(state, 'text_channel_id', None) and hasattr(self, 'get_channel'):
                ch = self.get_channel(state.text_channel_id)
            if not ch and guild and hasattr(guild, 'text_channels') and guild.text_channels:
                ch = guild.text_channels[0]
            await self._safe_delete_msg(msg, channel=ch, guild=guild)

        try:
            await asyncio.wait_for(
                asyncio.gather(*(_del(gid, m) for gid, m in targets), return_exceptions=True),
                timeout=15,
            )
        except (asyncio.TimeoutError, TimeoutError):
            log.warning('Timeout hapus panel saat shutdown')
        for gid, _ in targets:
            state = self.states.get(gid)
            if state is not None:
                async with state.lock:
                    state.message = None
                    state.now_message = None

    async def close(self):
        self._stopping = True
        try:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError, ValueError, AttributeError):
                    pass
        except RuntimeError:
            pass
        try:
            fut = self._save_persistent_queue()
            if fut is not None and hasattr(fut, '__await__'):
                try:
                    await fut
                except Exception:
                    pass
        except Exception as exc:
            log.debug('Gagal menyimpan persistent queue saat close: %s', exc)
        if self._exporter_task and not self._exporter_task.done():
            self._exporter_task.cancel()
        try:
            dump_runtime_state_offline()
        except Exception:
            pass
        for state in list(self.states.values()):
            async with state.lock:
                state.generation += 1
                for task in (state.idle_task, state.empty_task, state.afk_task, state.refresh_task, state.announce_task,
                             state.prefetch_task):
                    if task and not task.done():
                        task.cancel()
                state.idle_task = state.empty_task = state.afk_task = state.refresh_task = state.announce_task = None
                state.prefetch_task = state.prefetch_job = state.prefetch_track = None
                state.afk_paused = False
        for task in list(self._background_tasks):
            if not task.done():
                task.cancel()
        self._background_tasks.clear()
        try:
            await self._delete_all_panels()
        except Exception:
            pass
        try:
            fut = self._save_persistent_queue()
            if fut is not None and hasattr(fut, '__await__'):
                try:
                    await fut
                except Exception:
                    pass
        except Exception as exc:
            log.debug('Gagal menyimpan persistent queue pasca hapus panel: %s', exc)
        for view in list(getattr(self, 'persistent_views', [])):
            try:
                view.stop()
            except Exception:
                pass
        if getattr(self, '_panel_view', None):
            try:
                self._panel_view.stop()
            except Exception:
                pass
        for vc in list(getattr(self, 'voice_clients', [])):
            try:
                if hasattr(vc, 'stop') and callable(vc.stop):
                    vc.stop()
                source = getattr(vc, 'source', None)
                if source and hasattr(source, 'cleanup') and callable(source.cleanup):
                    try:
                        source.cleanup()
                    except Exception:
                        pass
                if hasattr(vc, 'disconnect') and callable(vc.disconnect):
                    dis_res = vc.disconnect(force=True)
                    if hasattr(dis_res, '__await__'):
                        try:
                            await asyncio.wait_for(dis_res, timeout=5.0)
                        except Exception:
                            pass
            except Exception:
                pass
        if self._exporter_task and not self._exporter_task.done():
            self._exporter_task.cancel()
        await super().close()

    async def _play_error(self, interaction: discord.Interaction, msg: str):
        """Kirim error /play hanya ke pengirimnya.

        /play di-defer publik (pesan "Ditambahkan ke antrian" memang untuk
        channel), dan followup PERTAMA selalu mengedit respons publik itu —
        flag ephemeral diabaikan. Hapus dulu respons publiknya agar error tidak
        tampil ke seluruh channel.
        """
        try:
            await interaction.delete_original_response()
        except Exception:
            pass
        return await interaction.followup.send(msg, ephemeral=True)

    async def cmd_play(self, interaction: discord.Interaction, lagu: str):
        voice = getattr(interaction.user, 'voice', None)
        if not interaction.guild or not voice or not voice.channel:
            return await interaction.response.send_message('Masuk voice channel dulu.', ephemeral=True)
        await interaction.response.defer(thinking=True)
        vc = interaction.guild.voice_client
        vc_channel_id = getattr(getattr(vc, 'channel', None), 'id', None)
        if vc and not getattr(vc, 'is_connected', lambda: False)():
            vc_channel_id = None
        if not vc or vc_channel_id is None:
            try:
                perms = voice.channel.permissions_for(interaction.guild.me) if interaction.guild.me else None
                if perms is not None and (not getattr(perms, 'connect', True) or not getattr(perms, 'speak', True)):
                    return await self._play_error(interaction, 'Bot butuh izin Connect + Speak di channel ini.')
                if vc:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass
                conn_res = voice.channel.connect(timeout=20, self_deaf=True)
                vc = await conn_res if hasattr(conn_res, '__await__') else conn_res
            except (asyncio.TimeoutError, TimeoutError):
                try:
                    cur = interaction.guild.voice_client
                    if cur:
                        await cur.disconnect(force=True)
                except Exception:
                    pass
                return await self._play_error(interaction, 'Timeout masuk voice. Coba lagi.')
            except discord.ClientException:
                return await self._play_error(interaction, 'Bot sudah dipakai di voice lain.')
            except Exception:
                log.exception('Gagal masuk voice')
                return await self._play_error(interaction, 'Gagal masuk voice. Cek izin Connect/Speak.')
        elif vc_channel_id != voice.channel.id:
            return await self._play_error(interaction, 'Bot sedang dipakai di voice channel lain.')
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await self._play_error(interaction, 'Server tidak valid.')
        try:
            tracks = await extract_tracks(lagu, interaction.user.mention)
            if not await self._enqueue_tracks(interaction.guild, tracks):
                state = self.states.setdefault(gid, QueueState())
                async with state.lock:
                    if not state.current and not state.queue:
                        gen = state.generation
                        should_idle = True
                    else:
                        should_idle = False
                if should_idle:
                    self._schedule_idle(interaction.guild, gen)
                return await self._play_error(interaction, f'Antrian penuh (maks {MAX_QUEUE} lagu).')
            state = self.states.setdefault(gid, QueueState())
            if len(tracks) == 1:
                msg = f'Ditambahkan ke antrian: **{discord.utils.escape_markdown(tracks[0].title or "Tanpa Judul")}**'
            else:
                msg = f'Ditambahkan {len(tracks)} lagu dari playlist ke antrian. Lagu pertama: **{discord.utils.escape_markdown(tracks[0].title or "Tanpa Judul")}**'
            await interaction.followup.send(msg)

            channel = interaction.channel
            if channel is None and getattr(interaction, 'channel_id', None) and interaction.guild:
                channel = interaction.guild.get_channel(interaction.channel_id)
            if channel is None and getattr(interaction, 'channel_id', None) and hasattr(self, 'get_channel'):
                channel = self.get_channel(interaction.channel_id)
            if channel and hasattr(channel, 'send'):
                channel_id = getattr(channel, 'id', None)
                async with state.lock:
                    existing = state.message
                    existing_channel_id = getattr(getattr(existing, 'channel', None), 'id', None)
                    need_new_panel = existing is None or existing_channel_id != channel_id
                    if need_new_panel and existing:
                        state.message = None
                if need_new_panel:
                    if existing:
                        try:
                            await self._safe_delete_msg(existing, guild=interaction.guild)
                        except Exception:
                            pass
                    try:
                        async with state.lock:
                            emb = self.embed(state)
                        new_msg = await channel.send(embed=emb, view=MusicPanel(self))
                        dup = False
                        async with state.lock:
                            if state.message is None:
                                state.message = new_msg
                                clean_cid = _clean_channel_id(channel_id)
                                if clean_cid:
                                    state.text_channel_id = clean_cid
                            else:
                                # /play paralel memasang panel lebih dulu: milik
                                # kita jadi duplikat — hapus agar tidak menggantung
                                # sebagai panel basi (B7).
                                dup = True
                        if dup and new_msg is not None:
                            try:
                                await self._safe_delete_msg(new_msg, guild=interaction.guild)
                            except Exception:
                                pass
                    except Exception:
                        log.exception('Gagal memunculkan panel otomatis saat play')
                else:
                    await self.refresh(state)
        except Exception as exc:
            log.warning('Pencarian gagal: %s', exc)
            await self._play_error(interaction, f'Gagal mencari atau memproses lagu: {exc}')
            state = self.states.setdefault(gid, QueueState())
            async with state.lock:
                if not state.current and not state.queue:
                    gen = state.generation
                    should_idle = True
                else:
                    should_idle = False
            if should_idle:
                self._schedule_idle(interaction.guild, gen)

    async def cmd_skip(self, interaction: discord.Interaction):
        if not _check_guild_only(interaction):
            return await interaction.response.send_message('Hanya di server.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ok, msg = _check_same_voice(interaction)
        if not ok:
            return await interaction.followup.send(msg, ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Server tidak valid.', ephemeral=True)
        state = self.states.setdefault(gid, QueueState())
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_skip_time', 0.0) < 0.5:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum lewati lagu lagi.', ephemeral=True)
            state._last_skip_time = now
        # M4: advance() sedang ekstraksi dan belum ada audio yang berputar ->
        # rekam skip; advance() yang jalan akan membuang track head.
        vc = interaction.guild.voice_client
        skip_recorded = False
        async with state.lock:
            if state._advancing > 0 and not (vc and (vc.is_playing() or vc.is_paused())):
                state._skip_pending = True
                skip_recorded = True
        if skip_recorded:
            return await interaction.followup.send('Lagu dilewati.', ephemeral=True)
        await self._stop_player(interaction.guild)
        async with state.lock:
            if state.current:
                _retire_skipped(state, state.current)
                state.current = None
            else:
                _skip_queue_head(state)
        await self.advance(interaction.guild)
        async with state.lock:
            should_idle = not state.queue and not state.current and not (vc and (vc.is_playing() or vc.is_paused())) and getattr(state, '_advancing', 0) == 0
            gen = state.generation
        if should_idle:
            self._schedule_idle(interaction.guild, gen)
        # removed # removed self._save_persistent_queue()
        await interaction.followup.send('Lagu dilewati.', ephemeral=True)

    async def cmd_back(self, interaction: discord.Interaction):
        if not _check_guild_only(interaction):
            return await interaction.response.send_message('Hanya di server.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ok, msg = _check_same_voice(interaction)
        if not ok:
            return await interaction.followup.send(msg, ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Server tidak valid.', ephemeral=True)
        state = self.states.get(gid)
        if not state:
            return await interaction.followup.send('Tidak ada riwayat lagu sebelumnya.', ephemeral=True)
        had_prev = False
        schedule_idle = False
        replayed_current = False
        gen = 0
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_back_time', 0.0) < 0.5:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum menekan back lagi.', ephemeral=True)
            state._last_back_time = now
            if state.history:
                prev = state.history.pop()
                if state.current:
                    state.queue.appendleft(state.current)
                state.queue.appendleft(prev)
                state.current = None
                had_prev = True
            elif state.current:
                # Riwayat kosong: hanya track saat ini yang bisa diputar ulang.
                state.queue.appendleft(state.current)
                state.current = None
                had_prev = True
                replayed_current = True
            else:
                had_prev = False
                vc = interaction.guild.voice_client if interaction.guild else None
                if not (vc and (vc.is_playing() or vc.is_paused())) and not state.queue:
                    state.current = None
                    gen = state.generation
                    schedule_idle = True
        if not had_prev:
            if schedule_idle:
                self._schedule_idle(interaction.guild, gen)
            return await interaction.followup.send('Tidak ada riwayat lagu sebelumnya.', ephemeral=True)
        await self._stop_player(interaction.guild)
        await self.advance(interaction.guild)
        if replayed_current:
            await interaction.followup.send('Riwayat kosong; lagu saat ini diputar ulang dari awal.', ephemeral=True)
        else:
            await interaction.followup.send('Memutar lagu sebelumnya.', ephemeral=True)

    async def cmd_shuffle(self, interaction: discord.Interaction):
        if not _check_guild_only(interaction):
            return await interaction.response.send_message('Hanya di server.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ok, msg = _check_same_voice(interaction)
        if not ok:
            return await interaction.followup.send(msg, ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Server tidak valid.', ephemeral=True)
        state = self.states.get(gid)
        if not state or len(state.queue) < 2:
            return await interaction.followup.send('Antrian kurang dari 2 lagu untuk diacak.', ephemeral=True)
        too_few = False
        debounce_blocked = False
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_shuffle_time', 0.0) < 0.5:
                debounce_blocked = True
            else:
                state._last_shuffle_time = now
                if len(state.queue) < 2:
                    too_few = True
                else:
                    too_few = False
                    items = list(state.queue)
                    random.shuffle(items)
                    for idx, itm in enumerate(items):
                        state.queue[idx] = itm
                    shuffled_len = len(state.queue)
        if debounce_blocked:
            return await interaction.followup.send('Mohon tunggu sebentar sebelum mengacak antrian lagi.', ephemeral=True)
        if too_few:
            return await interaction.followup.send('Antrian kurang dari 2 lagu untuk diacak.', ephemeral=True)
        self._save_persistent_queue()
        self._schedule_prefetch(interaction.guild, state)
        await interaction.followup.send(f'Antrian berhasil diacak ({shuffled_len} lagu).', ephemeral=True)
        await self.refresh(state)

    async def cmd_loop(self, interaction: discord.Interaction, mode: str | None = None):
        if not _check_guild_only(interaction):
            return await interaction.response.send_message('Hanya di server.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ok, msg = _check_same_voice(interaction)
        if not ok:
            return await interaction.followup.send(msg, ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Server tidak valid.', ephemeral=True)
        state = self.states.setdefault(gid, QueueState())
        if mode:
            clean_mode = mode.lower().strip()
            if clean_mode not in {'off', 'track', 'queue'}:
                return await interaction.followup.send('Mode loop tidak valid. Pilih: off, track, atau queue.', ephemeral=True)
            async with state.lock:
                now = time.monotonic()
                if now - getattr(state, '_last_loop_time', 0.0) < 0.3:
                    return await interaction.followup.send('Mohon tunggu sebentar sebelum mengganti mode loop lagi.', ephemeral=True)
                state._last_loop_time = now
                state.loop_mode = clean_mode
                loop_mode = state.loop_mode
        else:
            async with state.lock:
                now = time.monotonic()
                if now - getattr(state, '_last_loop_time', 0.0) < 0.3:
                    return await interaction.followup.send('Mohon tunggu sebentar sebelum mengganti mode loop lagi.', ephemeral=True)
                state._last_loop_time = now
                cycle = {'off': 'track', 'track': 'queue', 'queue': 'off'}
                state.loop_mode = cycle.get(state.loop_mode, 'off')
                loop_mode = state.loop_mode
        self._save_persistent_queue()
        mode_text = {'track': 'Ulang Lagu Ini (Track)', 'queue': 'Ulang Seluruh Antrian (Queue)', 'off': 'Mati (Off)'}
        await interaction.followup.send(f'Mode Loop: **{mode_text[loop_mode]}**', ephemeral=True)
        await self.refresh(state)

    async def cmd_autoplay(self, interaction: discord.Interaction):
        if not _check_guild_only(interaction):
            return await interaction.response.send_message('Hanya di server.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ok, msg = _check_same_voice(interaction)
        if not ok:
            return await interaction.followup.send(msg, ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Server tidak valid.', ephemeral=True)
        state = self.states.setdefault(gid, QueueState())
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_autoplay_time', 0.0) < 0.3:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum mengganti AutoPlay lagi.', ephemeral=True)
            state._last_autoplay_time = now
            state.autoplay = not state.autoplay
            state.autoplay_candidates.clear()
            autoplay_on = state.autoplay
        self._save_persistent_queue()
        status = 'Aktif' if autoplay_on else 'Nonaktif'
        await interaction.followup.send(f'AutoPlay sekarang: **{status}**', ephemeral=True)
        if autoplay_on:
            self._schedule_prefetch(interaction.guild, state)
            vc = interaction.guild.voice_client if interaction.guild else None
            if vc and getattr(vc, 'is_connected', lambda: False)() and not (getattr(vc, 'is_playing', lambda: False)() or getattr(vc, 'is_paused', lambda: False)()):
                await self.advance(interaction.guild)
        await self.refresh(state)

    async def quit_voice(self, guild: discord.Guild, clear_queue: bool = False, delete_panel: bool = True) -> None:
        guild_id = getattr(guild, 'id', None)
        state = self.states.get(guild_id) if guild_id else None
        old_now_message = None
        old_message = None
        current = asyncio.current_task()
        if state:
            async with state.lock:
                state.generation += 1
                if clear_queue:
                    state.queue.clear()
                    state.history.clear()
                    state.autoplay_candidates.clear()
                elif state.current is not None and not any(t is state.current for t in state.queue):
                    # Keluar tanpa reset (AFK timeout, dikick, koneksi voice putus):
                    # lagu yang sedang diputar jangan lenyap — taruh di kepala
                    # antrean agar lanjut saat bot dipanggil lagi.
                    state.queue.appendleft(state.current)
                state.current = None
                # Jangan cancel task yang sedang menjalankan quit_voice (mis. afk_task atau idle_task).
                # Bila task meng-cancel dirinya sendiri, await berikutnya langsung melempar CancelledError
                # sehingga vc.disconnect() tidak pernah terpanggil dan bot tersangkut di voice.
                for task in (state.idle_task, state.empty_task, state.afk_task, state.refresh_task, state.prefetch_task):
                    if task and not task.done() and task is not current:
                        task.cancel()
                state.idle_task = state.empty_task = state.afk_task = state.refresh_task = None
                state.prefetch_task = state.prefetch_job = state.prefetch_track = None
                state.track_started_at = None
                state.afk_paused = False
                announce_task = state.announce_task
                state.announce_task = None
                old_now_message = state.now_message
                state.now_message = None
                if delete_panel:
                    old_message = state.message
                    state.message = None
            if announce_task and not announce_task.done() and announce_task is not current:
                announce_task.cancel()
            ch = getattr(old_message, 'channel', None)
            if not ch and getattr(state, 'text_channel_id', None) and hasattr(guild, 'get_channel'):
                ch = guild.get_channel(state.text_channel_id)
            if not ch and getattr(state, 'text_channel_id', None) and hasattr(self, 'get_channel'):
                ch = self.get_channel(state.text_channel_id)
            if not ch and hasattr(guild, 'text_channels') and guild.text_channels:
                ch = guild.text_channels[0]
            now_ch = getattr(old_now_message, 'channel', None) or ch
            if not now_ch and getattr(state, 'text_channel_id', None) and hasattr(self, 'get_channel'):
                now_ch = self.get_channel(state.text_channel_id)
            if old_now_message is not None:
                await self._safe_delete_msg(old_now_message, channel=now_ch, guild=guild)
            if delete_panel and old_message is not None:
                await self._safe_delete_msg(old_message, channel=ch, guild=guild)
        vc = getattr(guild, 'voice_client', None)
        if vc:
            try:
                source = getattr(vc, 'source', None)
                if getattr(vc, 'is_playing', lambda: False)() or getattr(vc, 'is_paused', lambda: False)():
                    vc.stop()
                if source and hasattr(source, 'cleanup'):
                    try:
                        source.cleanup()
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                await asyncio.wait_for(vc.disconnect(force=True), timeout=10.0)
            except Exception:
                pass
        if state and not delete_panel:
            await self.refresh(state)
        self._save_persistent_queue()
        dump_runtime_state(self)
        if clear_queue:
            try:
                await asyncio.to_thread(clear_cache)
            except Exception as exc:
                log.debug('Gagal membersihkan cache: %s', exc)
            try:
                await asyncio.to_thread(gc.collect)
            except Exception:
                pass

    async def cmd_stop(self, interaction: discord.Interaction):
        if not _check_guild_only(interaction):
            return await interaction.response.send_message('Hanya di server.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ok, msg = _check_same_voice(interaction)
        if not ok:
            vc = interaction.guild.voice_client if interaction.guild else None
            if not vc or not getattr(vc, 'is_connected', lambda: False)():
                await self.quit_voice(interaction.guild, clear_queue=True)
                return await interaction.followup.send('Musik dihentikan, antrian direset, dan bot keluar voice.', ephemeral=True)
            return await interaction.followup.send(msg, ephemeral=True)
        await self.quit_voice(interaction.guild, clear_queue=True)
        await interaction.followup.send('Musik dihentikan, antrian direset, dan bot keluar voice.', ephemeral=True)

    async def cmd_quit(self, interaction: discord.Interaction):
        if not _check_guild_only(interaction):
            return await interaction.response.send_message('Hanya di server.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ok, msg = _check_same_voice(interaction)
        if not ok:
            vc = interaction.guild.voice_client if interaction.guild else None
            if not vc or not getattr(vc, 'is_connected', lambda: False)():
                await self.quit_voice(interaction.guild, clear_queue=True)
                return await interaction.followup.send('Bot keluar dari voice channel, antrian direset, dan cache dibersihkan.', ephemeral=True)
            return await interaction.followup.send(msg, ephemeral=True)
        await self.quit_voice(interaction.guild, clear_queue=True)
        await interaction.followup.send('Bot keluar dari voice channel, antrian direset, dan cache dibersihkan.', ephemeral=True)

    async def cmd_queue(self, interaction: discord.Interaction):
        if not _check_guild_only(interaction):
            return await interaction.response.send_message('Hanya di server.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Server tidak valid.', ephemeral=True)
        state = self.states.get(gid)
        if not state:
            return await interaction.followup.send('Antrian lagu kosong.', ephemeral=True)
        empty = False
        async with state.lock:
            if not state.queue and not state.current:
                empty = True
            else:
                try:
                    tracks = list(state.queue)[:10]
                    queue_len = len(state.queue)
                except RuntimeError:
                    tracks = []
                    queue_len = 0
                current_track = state.current
        if empty:
            return await interaction.followup.send('Antrian lagu kosong.', ephemeral=True)
        header = f"**Sedang Diputar:** {discord.utils.escape_markdown(current_track.title or '')}\n\n" if current_track else ""
        if tracks:
            text = '\n'.join(f"{i}. {discord.utils.escape_markdown(t.title or '')} ({t.duration_str})" for i, t in enumerate(tracks, 1))
            more = f"\n*...dan {queue_len - 10} lagu lainnya*" if queue_len > 10 else ""
            msg = f"{header}**Antrian Lagu ({queue_len} lagu):**\n{text}{more}"
        else:
            msg = f"{header}Antrian berikutnya kosong."
        await interaction.followup.send(msg[:1900], view=PlaylistView(self), ephemeral=True)

    async def cmd_pause(self, interaction: discord.Interaction):
        if not _check_guild_only(interaction):
            return await interaction.response.send_message('Hanya di server.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ok, msg = _check_same_voice(interaction)
        if not ok:
            return await interaction.followup.send(msg, ephemeral=True)
        vc = interaction.guild.voice_client if interaction.guild else None
        if not vc:
            return await interaction.followup.send('Bot tidak ada di voice channel.', ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Server tidak valid.', ephemeral=True)
        state = self.states.setdefault(gid, QueueState())
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_pause_time', 0.0) < 0.5:
                return await interaction.followup.send('Mohon tunggu sebentar sebelum menekan pause/resume lagi.', ephemeral=True)
            state._last_pause_time = now
        if vc.is_playing():
            vc.pause()
            await interaction.followup.send('Pemutaran dijeda.', ephemeral=True)
        elif vc.is_paused():
            async with state.lock:
                state.consecutive_playback_errors = 0
            vc.resume()
            await interaction.followup.send('Pemutaran dilanjutkan.', ephemeral=True)
        else:
            has_queue = False
            async with state.lock:
                if state.queue or state.current is not None:
                    has_queue = True
                    state.consecutive_playback_errors = 0
            if has_queue:
                await self.advance(interaction.guild)
                await interaction.followup.send(self._resume_result_text(vc, state), ephemeral=True)
            else:
                async with state.lock:
                    gen = state.generation
                self._schedule_idle(interaction.guild, gen)
                await interaction.followup.send('Tidak ada lagu yang aktif atau antrian kosong.', ephemeral=True)
        await self.refresh(state)

    @staticmethod
    def _resume_result_text(vc, state: QueueState) -> str:
        """Pesan /pause setelah advance(): jangan klaim melanjutkan bila tidak ada yang diputar."""
        if vc.is_playing() or vc.is_paused() or getattr(state, '_advancing', 0) > 0:
            return 'Melanjutkan pemutaran antrian lagu.'
        return 'Tidak ada lagu yang bisa diputar dari antrian.'

    async def cmd_volume(self, interaction: discord.Interaction, tingkat: int):
        if not _check_guild_only(interaction):
            msg = 'Hanya di server.'
            return await (interaction.response.send_message(msg, ephemeral=True) if not interaction.response.is_done() else interaction.followup.send(msg, ephemeral=True))
        ok, msg = _check_same_voice(interaction)
        if not ok:
            return await (interaction.response.send_message(msg, ephemeral=True) if not interaction.response.is_done() else interaction.followup.send(msg, ephemeral=True))
        if tingkat < 0 or tingkat > 200:
            msg = 'Volume harus antara 0% sampai 200%.'
            return await (interaction.response.send_message(msg, ephemeral=True) if not interaction.response.is_done() else interaction.followup.send(msg, ephemeral=True))
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            msg = 'Hanya di server.'
            return await (interaction.response.send_message(msg, ephemeral=True) if not interaction.response.is_done() else interaction.followup.send(msg, ephemeral=True))
        state = self.states.setdefault(gid, QueueState())
        async with state.lock:
            now = time.monotonic()
            if now - getattr(state, '_last_volume_time', 0.0) < 0.3:
                msg = 'Terlalu cepat, tunggu sebentar.'
                return await (interaction.response.send_message(msg, ephemeral=True) if not interaction.response.is_done() else interaction.followup.send(msg, ephemeral=True))
            state._last_volume_time = now
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self.change_volume(interaction, tingkat / 100.0)

    async def change_volume(self, interaction: discord.Interaction, target_vol: float):
        if not interaction.guild:
            return await interaction.followup.send('Hanya di server.', ephemeral=True)
        if not math.isfinite(target_vol):
            msg = 'Volume tidak valid.'
            if interaction.response.is_done():
                return await interaction.followup.send(msg, ephemeral=True)
            return await interaction.response.send_message(msg, ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Hanya di server.', ephemeral=True)
        state = self.states.setdefault(gid, QueueState())
        async with state.lock:
            state.volume = round(max(0.0, min(target_vol, 2.0)), 2)
            vol = state.volume
        self._save_persistent_queue()
        vc = interaction.guild.voice_client if interaction.guild else None
        if vc and getattr(vc, 'source', None):
            source = vc.source
            if isinstance(source, discord.PCMVolumeTransformer):
                source.volume = vol
        pct = int(round(vol * 100))
        msg = f'Volume diatur ke **{pct}%**.'
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        await self.refresh(state)

    async def cmd_help(self, interaction: discord.Interaction):
        """Daftar perintah. Ephemeral agar tidak mengotori channel."""
        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
        except Exception as exc:
            log.debug('Gagal defer /help: %s', exc)
        embed = discord.Embed(
            title='Perintah Bot Musik',
            description='Semua perintah bisa dipakai setelah bot masuk voice channel.',
            color=0x5865F2,
        )
        embed.add_field(
            name='▶️ Memutar',
            value=(
                '`/musik` — buka panel musik & panggil bot ke voice\n'
                '`/play <judul atau URL>` — putar lagu atau playlist\n'
                '`/pause` — jeda atau lanjutkan pemutaran\n'
                '`/skip` — lewati lagu sekarang\n'
                '`/back` — putar lagu sebelumnya\n'
                '`/stop` — hentikan musik dan keluar dari voice'
            ),
            inline=False,
        )
        embed.add_field(
            name='📋 Antrian',
            value=(
                '`/antrian` — lihat daftar antrian lagu\n'
                '`/shuffle` — acak antrian\n'
                '`/loop <off|track|queue>` — atur mode pengulangan\n'
                '`/autoplay` — rekomendasi otomatis berbasis YouTube Mix saat antrian habis'
            ),
            inline=False,
        )
        embed.add_field(
            name='⚙️ Lainnya',
            value=(
                '`/volume <0-200>` — atur volume\n'
                '`/quit` — keluarkan bot, reset antrian, bersihkan cache\n'
                '`/help` — tampilkan pesan ini'
            ),
            inline=False,
        )
        embed.set_footer(text='Panel tombol juga tersedia lewat /musik')
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except discord.HTTPException as exc:
            log.debug('Gagal kirim /help: %s', exc)

    async def summon(self, interaction: discord.Interaction):
        voice = getattr(interaction.user, 'voice', None)
        if not interaction.guild or not voice or not voice.channel:
            return await interaction.response.send_message('Masuk voice channel dulu.', ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        vc = interaction.guild.voice_client
        vc_channel_id = getattr(getattr(vc, 'channel', None), 'id', None)
        if vc and not getattr(vc, 'is_connected', lambda: False)():
            vc_channel_id = None
        if not vc or vc_channel_id is None:
            try:
                perms = voice.channel.permissions_for(interaction.guild.me) if interaction.guild.me else None
                if perms is not None and (not getattr(perms, 'connect', True) or not getattr(perms, 'speak', True)):
                    return await interaction.followup.send('Bot butuh izin Connect + Speak di channel ini.', ephemeral=True)
                if vc:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass
                conn_res = voice.channel.connect(timeout=20, self_deaf=True)
                vc = await conn_res if hasattr(conn_res, '__await__') else conn_res
            except (asyncio.TimeoutError, TimeoutError):
                try:
                    cur = interaction.guild.voice_client
                    if cur:
                        await cur.disconnect(force=True)
                except Exception:
                    pass
                return await interaction.followup.send('Timeout masuk voice. Coba lagi.', ephemeral=True)
            except discord.ClientException:
                return await interaction.followup.send('Bot sudah dipakai di voice lain.', ephemeral=True)
            except Exception:
                log.exception('Gagal masuk voice')
                return await interaction.followup.send('Gagal masuk voice. Cek izin Connect/Speak.', ephemeral=True)
        elif vc_channel_id != voice.channel.id:
            return await interaction.followup.send('Bot sedang dipakai di voice channel lain.', ephemeral=True)
        gid = getattr(interaction.guild, 'id', None)
        if not gid:
            return await interaction.followup.send('Server tidak valid.', ephemeral=True)
        state = self.states.setdefault(gid, QueueState())
        async with state.lock:
            old_msg = state.message
            if state.message:
                state.message = None
        if old_msg:
            try:
                await self._safe_delete_msg(old_msg, guild=interaction.guild)
            except Exception:
                pass

        channel = interaction.channel
        if channel is None and interaction.channel_id and interaction.guild:
            channel = interaction.guild.get_channel(interaction.channel_id)
        if channel is None and getattr(interaction, 'channel_id', None) and hasattr(self, 'get_channel'):
            channel = self.get_channel(interaction.channel_id)

        try:
            if not channel or not hasattr(channel, 'send'):
                return await interaction.followup.send('Tidak dapat menemukan text channel untuk menampilkan panel.', ephemeral=True)

            try:
                async with state.lock:
                    emb = self.embed(state)
                new_msg = await channel.send(embed=emb, view=MusicPanel(self))
                dup = False
                async with state.lock:
                    if state.message is None:
                        state.message = new_msg
                        clean_cid = _clean_channel_id(getattr(channel, 'id', None))
                        if clean_cid:
                            state.text_channel_id = clean_cid
                    else:
                        # /musik paralel memasang panel lebih dulu (B7).
                        dup = True
                if dup and new_msg is not None:
                    try:
                        await self._safe_delete_msg(new_msg, guild=interaction.guild)
                    except Exception:
                        pass
                await interaction.followup.send('Panel musik aktif di channel ini.', ephemeral=True)
            except discord.Forbidden:
                await interaction.followup.send('Bot butuh izin Send Messages + Embed Links di channel ini.', ephemeral=True)
            except Exception:
                log.exception('Gagal mengirim panel musik')
                await interaction.followup.send('Gagal memunculkan panel. Coba lagi.', ephemeral=True)
        finally:
            if vc and getattr(vc, 'is_connected', lambda: False)() and not (getattr(vc, 'is_playing', lambda: False)() or getattr(vc, 'is_paused', lambda: False)()):
                should_advance = False
                should_idle = False
                async with state.lock:
                    if state.current is not None:
                        if not any(t is state.current for t in state.queue):
                            state.queue.appendleft(state.current)
                        state.current = None
                    if state.queue:
                        should_advance = True
                    else:
                        if state.autoplay and (state.history or getattr(state, '_autoplay_seed', None)):
                            should_advance = True
                        else:
                            should_idle = True
                    gen = state.generation
                if should_advance:
                    await self.advance(interaction.guild)
                elif should_idle:
                    self._schedule_idle(interaction.guild, gen)

    def embed(self, state: QueueState) -> discord.Embed:
        embed = discord.Embed(color=0x2b2d31)
        avatar = getattr(self.user, 'display_avatar', None) if self.user else None
        avatar_url = getattr(avatar, 'url', None) if avatar else None
        embed.set_author(name="MUSIC PANEL", icon_url=avatar_url)

        track = state.current
        if track:
            title_clean = str(track.title or 'Unknown').replace('`', "'").strip() or 'Unknown'
            author_clean = str(track.author or 'Unknown').replace('`', "'").strip() or 'Unknown'
            requester_clean = str(track.requester or 'User').replace('`', "'").strip() or 'User'
            duration_clean = str(track.duration_str or '0:00').replace('`', "'").strip() or '0:00'
            embed.description = f"💿 `{title_clean[:200]}`"
            embed.add_field(name="🎧 Requested By", value=requester_clean[:100], inline=True)
            embed.add_field(name="⏱ Music Duration", value=f"`{duration_clean[:50]}`", inline=True)
            embed.add_field(name="🎙 Music Author", value=f"`{author_clean[:100]}`", inline=True)
        else:
            embed.description = "💿 `Tekan Playlist / ketik /play untuk memutar lagu`"
            try:
                raw_vol = float(state.volume)
                vol_pct = int(round(raw_vol * 100)) if math.isfinite(raw_vol) else 50
                vol_pct = max(0, min(vol_pct, 200))
            except (TypeError, ValueError, OverflowError):
                vol_pct = 50
            embed.add_field(name="🎧 Status", value="`Idle`", inline=True)
            embed.add_field(name="🔊 Volume", value=f"`{vol_pct}%`", inline=True)
            embed.add_field(name="📑 Antrian", value=f"`{len(state.queue)} lagu`", inline=True)

        return embed

    async def refresh(self, state: QueueState):
        # Coalesce refresh beruntun agar tidak spam edit Discord (M15).
        # Trailing edge: jika dipanggil saat task masih aktif, tandai pending agar
        # pembaruan terakhir tetap ter-render dan embed tidak basi (Bug 1.3).
        state._refresh_pending = True
        if state.refresh_task and not state.refresh_task.done():
            return
        async def _do():
            while True:
                state._refresh_pending = False
                await asyncio.sleep(0.5)
                if getattr(self, '_stopping', False) or (hasattr(self, 'is_closed') and self.is_closed()):
                    return
                msg = state.message
                if isinstance(msg, int) and getattr(state, 'text_channel_id', None):
                    ch = self.get_channel(state.text_channel_id)
                    if ch and hasattr(ch, 'fetch_message'):
                        try:
                            msg = await ch.fetch_message(msg)
                            async with state.lock:
                                state.message = msg
                        except Exception:
                            async with state.lock:
                                state.message = None
                            msg = None
                if not (msg and hasattr(msg, 'edit')):
                    return
                try:
                    async with state.lock:
                        embed = self.embed(state)
                    await msg.edit(embed=embed)
                except discord.HTTPException as err:
                    status = getattr(err, 'status', None)
                    if status != 429 and not (isinstance(status, int) and 500 <= status < 600):
                        async with state.lock:
                            if state.message is msg:
                                state.message = None
                    break
                except Exception:
                    # state.message bisa di-null-kan coroutine lain di sela await;
                    # jangan biarkan AttributeError jadi "task exception never
                    # retrieved" (L1).
                    log.debug('Refresh panel gagal', exc_info=True)
                    async with state.lock:
                        if state.message is msg:
                            state.message = None
                    break
                if not getattr(state, '_refresh_pending', False):
                    break
        try:
            state.refresh_task = asyncio.get_running_loop().create_task(_do())
        except RuntimeError:
            pass

    async def advance(self, guild: discord.Guild):
        """Pilih track berikutnya dan putar. Lock hanya untuk mutasi deque (C4)."""
        gid = getattr(guild, 'id', None)
        if not gid:
            return
        state = self.states.get(gid)
        if not state:
            return
        vc = guild.voice_client
        if not vc or not getattr(vc, 'is_connected', lambda: False)():
            log.warning('advance() dibatalkan: voice client tidak terhubung.')
            task = asyncio.create_task(self.quit_voice(guild, clear_queue=False))
            self._track_background_task(task)
            return
        if state._advance_lock.locked():
            state._advance_pending = True
            return
        async with state._advance_lock:
            while True:
                state._advance_pending = False
                vc = guild.voice_client
                if not vc or not getattr(vc, 'is_connected', lambda: False)():
                    break
                async with state.lock:
                    if state.idle_task and not state.idle_task.done():
                        state.idle_task.cancel()
                    state.idle_task = None
                    if vc.is_playing() or vc.is_paused():
                        return
                    # M4: tandai bahwa advance() benar-benar berjalan (fase ekstraksi/putar).
                    state._advancing += 1
                try:
                    await self._advance_loop(guild, state, vc)
                finally:
                    async with state.lock:
                        state._advancing = max(0, state._advancing - 1)

                if not getattr(state, '_advance_pending', False) or vc.is_playing() or vc.is_paused():
                    break

    async def _advance_loop(self, guild: discord.Guild, state: QueueState, vc) -> None:
        """Inti advance(): pilih, ekstraksi, putar. Selalu dipanggil dari advance()."""
        gen0 = state.generation  # F2: deteksi /stop atau reconnect di tengah jalan
        loop = asyncio.get_running_loop()
        consecutive_errors = 0
        autoplay_failed_urls: set[str] = set()
        gid = getattr(guild, 'id', None)
        g_name = getattr(guild, 'name', gid or 'unknown')
        while True:
            if consecutive_errors >= MAX_TRACK_RETRIES:
                log.error('3 lagu berturut-turut gagal diputar di guild %s. Pemutaran dihentikan agar sisa %d lagu di antrian tidak hilang.', g_name, len(state.queue))
                break

            channel = getattr(vc, 'channel', None)
            raw_members = getattr(channel, 'members', None)
            if isinstance(raw_members, (list, tuple)) and raw_members:
                humans = [m for m in raw_members if not getattr(m, 'bot', False)]
                if not humans:
                    log.info('Channel kosong tanpa pendengar manusia, membatalkan pemutaran di guild %s', g_name)
                    async with state.lock:
                        if not (state.afk_task and not state.afk_task.done()):
                            timeout = get_afk_timeout()
                            try:
                                state.afk_task = state.empty_task = asyncio.get_running_loop().create_task(
                                    self._afk_disconnect(guild, state.generation, timeout)
                                )
                            except RuntimeError:
                                pass
                    break

            # --- fase 1: pilih kandidat di dalam lock (cepat, tanpa I/O) ---
            async with state.lock:
                if vc.is_playing() or vc.is_paused():
                    return
                next_track = None
                if state.loop_mode == 'track' and state.current:
                    next_track = state.current
                elif state.queue:
                    next_track = state.queue[0]
                elif state.loop_mode == 'queue' and state.current:
                    next_track = state.current
                elif state.autoplay and (state.current or state.history):
                    next_track = None  # resolve di luar lock (M9)
                if not next_track and not (state.autoplay and (state.current or state.history)):
                    break

            # --- fase 2: autoplay resolve di luar lock (M9) ---
            is_autoplay = False
            if next_track is None and state.autoplay and (state.current or state.history):
                try:
                    async with state.lock:
                        if state.queue:
                            continue
                        seed_titles, seed_urls, played_urls = _autoplay_seeds(state)
                    played_urls.update(autoplay_failed_urls)

                    async with state.lock:
                        next_track = _take_autoplay_candidate(state, played_urls)
                    if next_track is None:
                        candidates = await fetch_recommendations(
                            seed_titles, played_urls, seed_urls=seed_urls)
                        async with state.lock:
                            if state.queue:
                                continue
                            state.autoplay_candidates = [c for c in candidates if c.url not in played_urls]
                            next_track = _take_autoplay_candidate(state, played_urls)

                    if next_track is None:
                        log.info('AutoPlay: tidak ada rekomendasi baru, pemutaran berhenti.')
                        break
                    is_autoplay = True
                    log.info('AutoPlay (Mix) memilih: %s', next_track.title)
                except Exception as exc:
                    log.warning('AutoPlay failed: %s', exc)
                    async with state.lock:
                        if state.queue:
                            continue
                    break
                if not next_track:
                    break

            if state.generation != gen0 or guild.voice_client is not vc:
                log.info('advance() basi (generation/voice berubah) sebelum ekstraksi; dibatalkan.')
                break

            # --- fase 3: extract stream di luar lock (C4) + batas thread (H3) ---
            try:
                job = state.prefetch_job
                if job is not None and not job.done() and state.prefetch_track is next_track:
                    # Prefetch sedang mengekstraksi track yang sama: tunggu hasilnya
                    # alih-alih mengekstraksi dua kali.
                    await asyncio.wait({job}, timeout=65)
                if _stream_fresh(next_track):
                    data = {'url': next_track.stream_url, 'title': next_track.title}
                else:
                    data = await run_extract(extract, next_track.url, timeout=60)
                    if isinstance(data, dict) and data.get('url'):
                        next_track.stream_url = data['url']
                        next_track.stream_ts = time.time()
                # F2: /stop atau reconnect selama ekstraksi membump generation dan
                # mengganti voice client. Lanjut memutar = memakai vc lama yang
                # sudah putus (ClientException) dan lagu baru tak pernah diputar.
                # Batalkan advance basi ini; advance baru dari /play yang jalan.
                if state.generation != gen0 or guild.voice_client is not vc:
                    log.info('advance() basi (generation/voice berubah) saat ekstraksi %s; dibatalkan.',
                             next_track.title)
                    state._skip_pending = False
                    return
                # M4: user menekan Skip selama ekstraksi -> jangan putar track ini;
                # buang head queue (bila berasal dari queue) lalu pilih kandidat
                # berikutnya. Jangan sentuh history/current: track ini belum
                # pernah diputar.
                skip_now = False
                async with state.lock:
                    if state._skip_pending:
                        state._skip_pending = False
                        skip_now = True
                        if state.queue:
                            if state.queue[0] is next_track:
                                state.queue.popleft()
                            else:
                                idx = next((i for i, t in enumerate(state.queue) if t is next_track), None)
                                if idx is not None:
                                    del state.queue[idx]
                            if state.loop_mode == 'queue' and state.queue and not any(t is next_track for t in state.queue):
                                state.queue.append(next_track)
                        elif state.loop_mode in ('track', 'queue') and state.current is next_track:
                            # Loop track / single-track loop queue: skip manual harus keluar
                            # dari track yang sama, bukan mengulangnya lagi.
                            state.current = None
                if skip_now:
                    log.info('Skip saat ekstraksi: %s dilewati.', next_track.title)
                    if getattr(next_track, 'url', None):
                        autoplay_failed_urls.add(next_track.url)
                    continue
                if isinstance(data, dict) and (data.get('is_live') or data.get('live_status') == 'is_live'):
                    log.warning('Live stream dilewati: %s', next_track.title)
                    async with state.lock:
                        if state.current is next_track:
                            state.current = None
                        if state.queue:
                            if state.queue[0] is next_track:
                                state.queue.popleft()
                            else:
                                idx = next((i for i, t in enumerate(state.queue) if t is next_track), None)
                                if idx is not None:
                                    del state.queue[idx]
                    consecutive_errors += 1
                    continue
                channel = getattr(vc, 'channel', None)
                raw_bitrate = getattr(channel, 'bitrate', 96000)
                try:
                    bitrate_kbps = int(raw_bitrate) // 1000
                    bitrate_kbps = min(max(bitrate_kbps, 64), 160)
                except (TypeError, ValueError, OverflowError):
                    bitrate_kbps = 96
                source = None
                try:
                    source = source_for(data, volume=state.volume)
                    async with state.lock:
                        if state.generation != gen0 or guild.voice_client is not vc or vc.is_playing() or vc.is_paused():
                            try:
                                source.cleanup()
                            except Exception:
                                pass
                            return
                        generation = state.generation

                    def after(error, _gen=generation):
                        if error:
                            log.error('Audio playback error: %s', error)
                            try:
                                next_track.stream_url = None
                                next_track.stream_ts = 0
                            except Exception:
                                pass
                        # Skip/back manual: after() dari vc.stop() diabaikan,
                        # advance manual di handler yang jalan — anti dobel.
                        async def _after_dispatch():
                            gid = getattr(guild, 'id', None)
                            if not gid:
                                return
                            st = self.states.get(gid)
                            if st is None:
                                return
                            skip = False
                            async with st.lock:
                                if _gen != st.generation:
                                    skip = True
                                if getattr(st, '_skip_armed', False):
                                    st._skip_armed = False
                            if skip:
                                return
                            if error:
                                circuit_broken = False
                                async with st.lock:
                                    if st.current:
                                        st.current.stream_url = None
                                        st.current.stream_ts = 0
                                    st.consecutive_playback_errors = getattr(st, 'consecutive_playback_errors', 0) + 1
                                    if st.consecutive_playback_errors >= MAX_TRACK_RETRIES:
                                        circuit_broken = True
                                        log.error(
                                            '%d lagu berturut-turut gagal diputar di guild %s akibat stream error. '
                                            'Circuit breaker aktif, pemutaran dihentikan agar antrian aman.',
                                            st.consecutive_playback_errors, getattr(guild, 'name', gid or 'unknown')
                                        )
                                        if st.current and not any(t is st.current for t in st.queue) and (not st.queue or st.queue[0] is not st.current):
                                            st.queue.appendleft(st.current)
                                        st.current = None
                                if circuit_broken:
                                    self._save_persistent_queue()
                                    await self.refresh(st)
                                    self._schedule_idle(guild, st.generation)
                                    return
                                await asyncio.sleep(1.0)
                                if getattr(self, '_stopping', False) or self.is_closed():
                                    return
                            else:
                                async with st.lock:
                                    st.consecutive_playback_errors = 0
                            await self.finished(guild, _gen)
                        coro = _after_dispatch()
                        try:
                            fut = asyncio.run_coroutine_threadsafe(coro, loop)
                        except RuntimeError:
                            coro.close()
                            return
                        def _cb(f):
                            if f.cancelled():
                                return
                            try:
                                exc = f.exception()
                            except Exception:
                                return
                            if exc:
                                log.error('Queue advance failed: %s', exc)
                        fut.add_done_callback(_cb)

                    try:
                        vc.play(source, after=after, application='audio', bitrate=bitrate_kbps, signal_type='music')
                    except discord.ClientException as exc:
                        log.error('vc.play gagal: %s', exc)
                        if 'Not connected to voice' in str(exc) or not getattr(vc, 'is_connected', lambda: False)():
                            if source is not None:
                                try:
                                    source.cleanup()
                                except Exception:
                                    pass
                            quit_task = loop.create_task(self.quit_voice(guild, clear_queue=False))
                            self._track_background_task(quit_task)
                            return
                        if vc.is_playing() or vc.is_paused():
                            if source is not None:
                                try:
                                    source.cleanup()
                                except Exception:
                                    pass
                            return
                        raise
                except Exception:
                    if source is not None:
                        try:
                            source.cleanup()
                        except Exception:
                            pass
                    raise
                # --- fase 4: commit sukses di dalam lock (C1/C2/C3) ---
                # played harus selalu terdefinisi untuk pengumuman now-playing.
                played = next_track
                async with state.lock:
                    if state.generation != gen0 or getattr(guild, 'voice_client', None) is not vc:
                        return
                    state._skip_armed = False
                    state._skip_pending = False
                    if (state.loop_mode == 'track' or (state.loop_mode == 'queue' and not state.queue)) and state.current is next_track:
                        pass
                    else:
                        if state.queue:
                            if state.queue[0] is next_track:
                                state.queue.popleft()
                            else:
                                idx = next((i for i, t in enumerate(state.queue) if t is next_track), None)
                                if idx is not None:
                                    del state.queue[idx]
                        if state.current:
                            if state.loop_mode == 'queue':
                                state.queue.append(state.current)
                            if state.current is not next_track:
                                state.history.append(state.current)
                                if len(state.history) > 20:
                                    state.history.popleft()
                        state.current = next_track
                    state.track_started_at = time.monotonic()
                self._save_persistent_queue()
                self._schedule_prefetch(guild, state, restart=True)
                await self.refresh(state)
                self._announce(guild, played)
                return
            except Exception as exc:
                consecutive_errors += 1
                # Timeout sengaja TIDAK dianggap sementara: thread yt-dlp yang timeout
                # tetap hidup (H3), jadi mencoba URL yang sama lagi hanya menumpuk
                # thread zombie sampai MAX_EXTRACT_THREADS penuh.
                transient = isinstance(exc, TransientExtractionError)
                log.warning('Tidak bisa memutar (%d/3): %s (penyebab: %s)', consecutive_errors, next_track.title, exc)
                try:
                    if next_track:
                        next_track.stream_url = None
                        next_track.stream_ts = 0.0
                except Exception:
                    pass
                if is_autoplay and next_track:
                    autoplay_failed_urls.add(next_track.url)
                if transient and not is_autoplay and consecutive_errors < MAX_TRACK_RETRIES:
                    async with state.lock:
                        skip_requested = state._skip_pending
                    if not skip_requested:
                        # Gangguan sementara (server sibuk / rate limit 429), bukan
                        # lagu rusak: jangan ubah urutan antrean. Tunggu sebentar lalu
                        # coba lagu yang sama; tetap dihitung ke MAX_TRACK_RETRIES.
                        await asyncio.sleep(TRANSIENT_RETRY_DELAY * consecutive_errors)
                        continue
                async with state.lock:
                    # F1: konsumsi _skip_pending apa pun. Bila tidak, skip yang
                    # menargetkan track gagal ini tetap "menggantung" dan ikut
                    # membuang track BERIKUTNYA (satu skip = dua lagu hilang).
                    state._skip_pending = False
                    if consecutive_errors >= MAX_TRACK_RETRIES:
                        break
                    # Gagal permanen (C3): jangan buang ke history. Pindahkan track ke
                    # ekor antrean agar lagu lain tetap jalan dan track ini dicoba lagi
                    # nanti; bila tidak ada track lain, berhenti.
                    if state.queue and any(t is next_track for t in state.queue) and len(state.queue) > 1:
                        idx = next((i for i, t in enumerate(state.queue) if t is next_track), None)
                        if idx is not None:
                            del state.queue[idx]
                            state.queue.append(next_track)
                    elif state.current is next_track and len(state.queue) > 0:
                        state.history.append(state.current)
                        if len(state.history) > 20:
                            state.history.popleft()
                        state.current = None
                    elif is_autoplay and any(c.url not in autoplay_failed_urls for c in state.autoplay_candidates):
                        pass
                    else:
                        if consecutive_errors > 0:
                            consecutive_errors = MAX_TRACK_RETRIES
                        break

        async with state.lock:
            # Kalau loop berhenti tanpa ada yang berputar, `current` tidak boleh
            # dianggap masih diputar: kalau tidak, /play berikutnya akan mengira
            # sudah ada track aktif dan tidak pernah memajukan antrian, dan
            # idle-disconnect tidak akan pernah terjadwal (bot tertahan di voice).
            if not (vc.is_playing() or vc.is_paused()):
                state._skip_armed = False
                state._skip_pending = False
                if consecutive_errors >= MAX_TRACK_RETRIES:
                    state.consecutive_playback_errors = consecutive_errors
                if state.current is not None:
                    if state.loop_mode != 'track' or consecutive_errors > 0:
                        state.history.append(state.current)
                        if len(state.history) > 20:
                            state.history.popleft()
                        if consecutive_errors < MAX_TRACK_RETRIES or state.current is not next_track:
                            if state.loop_mode == 'queue' and not any(t is state.current for t in state.queue):
                                state.queue.append(state.current)
                        state.current = None
            self._save_persistent_queue()
            schedule_idle = (
                state.current is None
                and not (vc.is_playing() or vc.is_paused())
                and not (state.afk_task and not state.afk_task.done())
            )
            gen = state.generation
        await self.refresh(state)
        if schedule_idle:
            self._schedule_idle(guild, gen)

    async def _announce_now_playing(self, guild: discord.Guild, track) -> None:
        """Kirim pesan judul lagu baru; hapus pesan judul lama biar chat bersih."""
        gid = getattr(guild, 'id', None)
        if not gid or track is None:
            return
        state = self.states.get(gid)
        if state is None:
            return
        panel_msg = getattr(state, 'message', None)
        channel = getattr(panel_msg, 'channel', None) if panel_msg else None
        if channel is None and getattr(state, 'text_channel_id', None):
            if hasattr(guild, 'get_channel'):
                channel = guild.get_channel(state.text_channel_id)
            if channel is None and hasattr(self, 'get_channel'):
                channel = self.get_channel(state.text_channel_id)
        old = getattr(state, 'now_message', None)
        if old is not None:
            if hasattr(old, 'delete') and callable(old.delete):
                await self._safe_delete_msg(old, guild=guild)
            else:
                await self._safe_delete_msg(old, channel=channel, guild=guild)
            async with state.lock:
                if state.now_message is old:
                    state.now_message = None
        try:
            if channel is None:
                return
            gen0 = state.generation
            msg_fut = asyncio.ensure_future(channel.send(
                f'Now playing: **{discord.utils.escape_markdown(track.title or "")}**'))
            sent_msg = await asyncio.shield(msg_fut)
            async with state.lock:
                if state.generation == gen0 and (state.current is track or state.current is None):
                    state.now_message = sent_msg
                else:
                    if sent_msg:
                        asyncio.ensure_future(self._safe_delete_msg(sent_msg, channel=channel, guild=guild))
        except asyncio.CancelledError:
            def _cleanup_sent(f):
                if not f.cancelled():
                    try:
                        m = f.result()
                        if m:
                            asyncio.ensure_future(self._safe_delete_msg(m, guild=guild))
                    except Exception:
                        pass
            msg_fut.add_done_callback(_cleanup_sent)
            raise
        except discord.HTTPException:
            async with state.lock:
                state.now_message = None
        except Exception:
            log.debug('Gagal kirim now-playing', exc_info=True)

    def _announce(self, guild: discord.Guild, track) -> None:
        """Jadwalkan pengumuman now-playing dengan referensi task yang disimpan.

        create_task tanpa referensi bisa di-GC sebelum selesai, dan exception di
        dalamnya hilang tanpa jejak.
        """
        gid = getattr(guild, 'id', None)
        if not gid or track is None:
            return
        state = self.states.get(gid)
        if state is None:
            return
        previous = getattr(state, 'announce_task', None)
        if previous is not None and previous is not asyncio.current_task() and not previous.done():
            previous.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _safe_announce():
            async with state.lock:
                if getattr(state, 'announce_task', None) is not task:
                    return
            await self._announce_now_playing(guild, track)

        task = loop.create_task(_safe_announce())
        state.announce_task = task

        def _done(fut):
            if fut.cancelled():
                return
            try:
                exc = fut.exception()
            except Exception:
                return
            if exc:
                log.error('Gagal mengumumkan now-playing: %s', exc)

        task.add_done_callback(_done)

    def _schedule_prefetch(self, guild: discord.Guild, state: QueueState, restart: bool = False) -> None:
        """Pastikan ada satu prefetch hidup untuk lagu berikutnya.

        restart=True dipakai saat lagu baru mulai (sisa waktu berubah): prefetch
        yang masih menunggu diganti. Pemanggil lain (antrean/AutoPlay berubah)
        cukup memastikan ada satu — prefetch memilih target terbaru saat bangun.
        Prefetch yang sedang mengekstraksi tidak dibatalkan; ia menghitung ulang
        target dan jadwalnya setelah selesai.
        """
        task = state.prefetch_task
        if task is not None and not task.done():
            if not restart or state.prefetch_job is not None:
                return
            task.cancel()
        vc = getattr(guild, 'voice_client', None)
        playing = bool(vc and (vc.is_playing() or vc.is_paused()))
        if state.current is None or not playing or getattr(self, '_stopping', False):
            state.prefetch_task = None
            return
        try:
            state.prefetch_task = asyncio.get_running_loop().create_task(self._prefetch_next(guild, state))
        except RuntimeError:
            state.prefetch_task = None

    async def _prefetch_target(self, state: QueueState) -> Track | None:
        """Track yang akan diputar advance() berikutnya (cermin fase 1-2 _advance_loop)."""
        async with state.lock:
            if state.loop_mode == 'track' and state.current:
                return state.current
            if state.queue:
                return state.queue[0]
            if state.loop_mode == 'queue' and state.current:
                return state.current
            if not (state.autoplay and (state.current or state.history)):
                return None
            seed_titles, seed_urls, played_urls = _autoplay_seeds(state)
            candidate = next((c for c in state.autoplay_candidates if c.url not in played_urls), None)
        if candidate is not None:
            return candidate
        # Antrean habis + AutoPlay: ambil daftar Mix lebih awal juga, supaya
        # transisi tidak menunggu ekstraksi Mix maupun stream-nya.
        candidates = await fetch_recommendations(seed_titles, played_urls, seed_urls=seed_urls)
        async with state.lock:
            if state.queue or state.autoplay_candidates or not state.autoplay:
                return None  # state berubah selama fetch; biarkan advance() yang memilih
            state.autoplay_candidates = [c for c in candidates if c.url not in played_urls]
            return next(iter(state.autoplay_candidates), None)

    async def _prefetch_next(self, guild: discord.Guild, state: QueueState) -> None:
        """Ekstraksi stream lagu berikutnya selagi lagu sekarang masih diputar.

        Tanpa ini advance() baru mengekstraksi saat lagu selesai, sehingga ada jeda
        hening sepanjang waktu ekstraksi. Jumlah ekstraksi tetap sama, hanya lebih
        awal. Kegagalan diabaikan: advance() mengekstraksi seperti biasa.
        """
        last_target = None
        try:
            while True:
                delay = _prefetch_delay(state)
                if delay > 0:
                    await asyncio.sleep(delay)
                if getattr(self, '_stopping', False) or self.is_closed():
                    return
                vc = getattr(guild, 'voice_client', None)
                if not vc or not getattr(vc, 'is_connected', lambda: False)() or state.current is None:
                    return
                target = await self._prefetch_target(state)
                if target is None or target is last_target or _stream_fresh(target):
                    return
                last_target = target
                job = asyncio.ensure_future(run_extract(extract, target.url, timeout=60))
                state.prefetch_track = target
                state.prefetch_job = job
                try:
                    data = await job
                finally:
                    if state.prefetch_job is job:
                        state.prefetch_job = None
                        state.prefetch_track = None
                if isinstance(data, dict) and data.get('url'):
                    target.stream_url = data['url']
                    target.stream_ts = time.time()
                    log.info('Prefetch stream siap: %s', target.title)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info('Prefetch dilewati (diekstraksi ulang saat giliran): %s', exc)

    def _arm_afk_if_empty(self, guild: discord.Guild) -> bool:
        """Pasang timer AFK bila bot ada di voice channel tanpa pendengar manusia.

        Timer AFK sebelumnya hanya dipasang dari on_voice_state_update dan
        _advance_loop. Dua jalur itu bisa terlewat: semua manusia keluar saat
        bot masih connecting (event datang ketika vc.channel belum ada sehingga
        handler return lebih awal), event hilang saat gateway resume, atau bot
        masuk room yang sudah kosong. Tanpa timer, bot tertahan di room kosong
        selamanya. Helper ini dipanggil watchdog periodik agar kondisi itu
        selalu terdeteksi ulang.
        """
        gid = getattr(guild, 'id', None)
        if not gid:
            return False
        if getattr(self, '_stopping', False) or self.is_closed():
            return False
        vc = getattr(guild, 'voice_client', None)
        if not vc or not getattr(vc, 'is_connected', lambda: False)() or not getattr(vc, 'channel', None):
            return False
        raw_members = getattr(vc.channel, 'members', None)
        if not isinstance(raw_members, (list, tuple)):
            return False
        if any(not getattr(m, 'bot', False) for m in raw_members):
            return False
        state = self.states.get(gid) or self.states.setdefault(gid, QueueState())
        if state.afk_task and not state.afk_task.done():
            return False
        timeout = get_afk_timeout()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        try:
            state.afk_task = state.empty_task = loop.create_task(
                self._afk_disconnect(guild, state.generation, timeout)
            )
        except RuntimeError:
            return False
        log.info('Room kosong terdeteksi tanpa event (watchdog), timer AFK %s detik dipasang di guild %s',
                 int(timeout), getattr(guild, 'name', gid))
        return True

    async def _afk_watchdog(self, interval: float = 30.0) -> None:
        """Sapu berkala: pasang timer AFK untuk room kosong yang lolos dari event."""
        while True:
            try:
                await asyncio.sleep(interval)
                if getattr(self, '_stopping', False) or self.is_closed():
                    return
                for guild in list(self.guilds):
                    try:
                        if self._arm_afk_if_empty(guild):
                            dump_runtime_state(self)
                    except Exception as exc:
                        log.debug('AFK watchdog lewati guild %s: %s', getattr(guild, 'id', None), exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning('AFK watchdog error: %s', exc)

    def _schedule_idle(self, guild: discord.Guild, generation: int) -> None:
        gid = getattr(guild, 'id', None)
        if not gid:
            return
        state = self.states.get(gid)
        if not state:
            return
        if state.idle_task and not state.idle_task.done():
            state.idle_task.cancel()
        try:
            state.idle_task = asyncio.get_running_loop().create_task(self.idle_disconnect(guild, generation))
        except RuntimeError:
            pass

    async def finished(self, guild: discord.Guild, generation: int):
        gid = getattr(guild, 'id', None)
        if not gid:
            return
        state = self.states.get(gid)
        if not state:
            return
        # finished() tidak null-kan current di sini (C1); advance() yang commit history.
        await self.advance(guild) if generation == state.generation else None

    async def idle_disconnect(self, guild: discord.Guild, generation: int):
        gid = getattr(guild, 'id', None)
        if not gid:
            return
        # Timer antrean-habis mengikuti AFK_TIMEOUT_SECONDS seperti timer
        # room-kosong (_afk_disconnect) — sebelumnya hard-coded 180 sehingga
        # env var hanya mengubah salah satu dari dua timer keluar otomatis.
        timeout = get_afk_timeout()
        if not (isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout > 0):
            timeout = 180.0
        try:
            await asyncio.sleep(timeout)
            state = self.states.get(gid)
            if not state:
                return
            should_quit = False
            async with state.lock:
                cb_tripped = getattr(state, 'consecutive_playback_errors', 0) >= MAX_TRACK_RETRIES
                vc = getattr(guild, 'voice_client', None)
                playing_fn = getattr(vc, 'is_playing', None)
                paused_fn = getattr(vc, 'is_paused', None)
                playing_val = playing_fn() if callable(playing_fn) else False
                paused_val = paused_fn() if callable(paused_fn) else False
                is_p = playing_val if isinstance(playing_val, bool) else False
                is_pz = paused_val if isinstance(paused_val, bool) else False
                not_playing = not (is_p or is_pz)
                if state.generation == generation and state.current is None and (not state.queue or cb_tripped) and not_playing and vc:
                    should_quit = True
            if should_quit:
                dur_str = "3 menit" if timeout == 180 else (f"{int(timeout // 60)} menit" if timeout >= 60 else f"{int(timeout)} detik")
                log.info('Idle %s tanpa antrian aktif di guild %s, bot keluar.', dur_str, getattr(guild, 'name', gid))
                await self.quit_voice(guild, clear_queue=False)
        except asyncio.CancelledError:
            pass
        finally:
            gid = getattr(guild, 'id', None)
            st = self.states.get(gid) if gid else None
            if st:
                try:
                    cur_t = asyncio.current_task()
                    if st.idle_task and (st.idle_task.done() or st.idle_task is cur_t):
                        st.idle_task = None
                except Exception:
                    pass

    async def on_voice_state_update(self, member, before, after):
        if getattr(self, '_stopping', False) or self.is_closed():
            return
        guild = getattr(member, 'guild', None)
        gid = getattr(guild, 'id', None)
        if not guild or not gid:
            return

        state = self.states.setdefault(gid, QueueState())
        bot_user_id = getattr(getattr(self, 'user', None), 'id', None)
        mid = getattr(member, 'id', None)
        is_bot = (bot_user_id is not None and mid == bot_user_id)

        # L7: optimisasi aman (bukan debounce). Bila member BUKAN bot dan
        # channel-nya tidak berubah, event ini hanya toggle mute/deaf/stream —
        # jumlah pendengar manusia di channel bot IDENTIK, sehingga keputusan
        # AFK/auto-pause/auto-resume pasti sama. Lewati pekerjaan mahal
        # (dump_runtime_state = tulis file tiap event, refresh UI) agar eMMC STB
        # tidak aus oleh event mute/deaf yang berisik. Event join/leave/pindah
        # selalu punya channel berbeda, jadi tidak pernah dilewati.
        before_ch = getattr(before, 'channel', None)
        after_ch = getattr(after, 'channel', None)
        if not is_bot and before_ch is not None and before_ch == after_ch:
            return

        # 1. Edge case: bot itu sendiri dikeluarkan atau terputus dari voice
        if is_bot and before_ch is not None and after_ch is None:
            async with state.lock:
                if state.afk_task and not state.afk_task.done():
                    state.afk_task.cancel()
                state.afk_task = state.empty_task = None
                state.afk_paused = False

            await asyncio.sleep(2)
            if getattr(self, '_stopping', False) or self.is_closed():
                return
            vc = getattr(guild, 'voice_client', None)
            if not vc or not getattr(vc, 'is_connected', lambda: False)() or not getattr(vc, 'channel', None):
                log.info('Bot dikeluarkan atau terputus dari voice di guild %s (%s)', getattr(guild, 'name', 'unknown'), gid)
                await self.quit_voice(guild, clear_queue=False)
            return

        # 2. Cek apakah bot terhubung ke voice channel di guild ini
        vc = getattr(guild, 'voice_client', None)
        if not vc or not getattr(vc, 'is_connected', lambda: False)() or not getattr(vc, 'channel', None):
            async with state.lock:
                if state.afk_task and not state.afk_task.done():
                    state.afk_task.cancel()
                state.afk_task = state.empty_task = None
                state.afk_paused = False
            return

        bot_channel = vc.channel

        # 3. Hitung jumlah pendengar manusia (bukan bot) di channel bot
        human_listeners = [m for m in getattr(bot_channel, 'members', []) if not getattr(m, 'bot', False)]
        num_humans = len(human_listeners)

        if num_humans == 0:
            # Tidak ada pendengar manusia di room tempat bot berada
            # Auto-pause jika sedang memutar audio
            if getattr(vc, 'is_playing', lambda: False)():
                try:
                    vc.pause()
                    async with state.lock:
                        state.afk_paused = True
                except Exception:
                    pass
                await self.refresh(state)

            dump_runtime_state(self)

            # Mulai timer AFK jika belum berjalan
            async with state.lock:
                if state.afk_task and not state.afk_task.done():
                    return
                timeout = get_afk_timeout()
                try:
                    state.afk_task = state.empty_task = asyncio.get_running_loop().create_task(
                        self._afk_disconnect(guild, state.generation, timeout)
                    )
                except RuntimeError:
                    pass
        else:
            # Ada pendengar manusia di channel bot
            # Batalkan timer AFK & idle
            should_refresh = False
            should_advance = False
            should_schedule_idle = False
            async with state.lock:
                if state.afk_task and not state.afk_task.done():
                    state.afk_task.cancel()
                state.afk_task = state.empty_task = None
                if state.idle_task and not state.idle_task.done():
                    state.idle_task.cancel()
                    state.idle_task = None

                # Lanjutkan pemutaran jika sebelumnya di-pause oleh AFK Guard
                if state.afk_paused:
                    if getattr(vc, 'is_paused', lambda: False)():
                        try:
                            vc.resume()
                        except Exception:
                            pass
                    elif not getattr(vc, 'is_playing', lambda: False)():
                        should_advance = bool(state.current or state.queue or state.autoplay)
                        should_schedule_idle = not should_advance
                    state.afk_paused = False
                    should_refresh = True
                elif not getattr(vc, 'is_playing', lambda: False)() and not getattr(vc, 'is_paused', lambda: False)():
                    if state.current or state.queue or state.autoplay:
                        should_advance = True
                    else:
                        should_schedule_idle = True
                gen = state.generation

            if should_refresh:
                await self.refresh(state)
            if should_advance:
                try:
                    task = asyncio.get_running_loop().create_task(self.advance(guild))
                    # Disimpan ke self._background_tasks melalui _track_background_task
                    self._track_background_task(task)
                except RuntimeError:
                    pass
            elif should_schedule_idle:
                self._schedule_idle(guild, gen)
            dump_runtime_state(self)

    async def _afk_disconnect(self, guild: discord.Guild, generation: int, timeout: float | None = None):
        gid = getattr(guild, 'id', None)
        if not gid:
            return
        if timeout is None:
            timeout = get_afk_timeout()
        if not (isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout > 0):
            timeout = 180.0
        try:
            await asyncio.sleep(timeout)
            vc = getattr(guild, 'voice_client', None)
            if vc and getattr(vc, 'channel', None):
                raw_members = getattr(vc.channel, 'members', [])
                humans = [m for m in raw_members if not getattr(m, 'bot', False)]
                # Penentu satu-satunya adalah room yang MASIH kosong saat timer
                # habis. generation tidak dipakai: skip/back membump generation
                # tanpa ada yang masuk room, dan task ini sudah dibatalkan oleh
                # on_voice_state_update (user masuk) maupun quit_voice.
                if not humans:
                    dur_str = "3 menit" if timeout == 180 else (f"{int(timeout // 60)} menit" if timeout >= 60 else f"{int(timeout)} detik")
                    log.info("AFK timeout: room kosong selama %s, bot keluar dari voice channel", dur_str)
                    await self.quit_voice(guild, clear_queue=False)
        except asyncio.CancelledError:
            pass
        finally:
            gid = getattr(guild, 'id', None)
            state = self.states.get(gid) if gid else None
            if state:
                try:
                    cur_t = asyncio.current_task()
                    if state.afk_task and (state.afk_task.done() or state.afk_task is cur_t):
                        state.afk_task = None
                    if state.empty_task and (state.empty_task.done() or state.empty_task is cur_t):
                        state.empty_task = None
                except Exception:
                    pass

    async def _empty_disconnect(self, guild: discord.Guild, generation: int):
        await self._afk_disconnect(guild, generation)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    token = os.getenv('DISCORD_TOKEN')
    if not token:
        raise SystemExit('DISCORD_TOKEN belum disetel.')
    MusicBot().run(token)
