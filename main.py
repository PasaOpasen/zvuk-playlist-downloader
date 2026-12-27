#!/usr/bin/env python3
"""Скачивание плейлистов и избранного Zvuk по ссылке или ID.

Токен берётся из --token, переменной ZVUK_TOKEN или файла .env / token.txt.
К API ходим редко: треки запрашиваются страницами, файлы качаются
по одному с большой паузой и длинным таймаутом.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence
from urllib.parse import urlparse

from zvuk_music import (
    BotDetectedError,
    Client,
    RateLimitError,
    StreamQuality,
    TimedOutError,
    UnauthorizedError,
)
from zvuk_music.models import SimpleTrack

PLAYLIST_ID_RE = re.compile(r"/playlist/(\d+)", re.IGNORECASE)
FAVORITES_PATH_RE = re.compile(r"^/(?:favorites|favourite)(?:/tracks)?/?$", re.IGNORECASE)
FAVORITES_ALIASES = frozenset({"favorites", "favourite", "favorite", "liked", "любимое"})
FAVORITES_ID = "favorites"
FAVORITES_TITLE = "Любимое"
UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
TOKEN_FILES = (".env", "token.txt")

DEFAULT_TIMEOUT = 120.0
DEFAULT_DELAY = 5.0
DEFAULT_PAGE_SIZE = 100
# getTracks на пачке около 100 ID часто возвращает пустой список.
GET_TRACKS_BATCH_SIZE = 50
DEFAULT_OUTPUT = "downloads"
AUDIO_SUFFIXES = {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav", ".weba", ".webm"}
TRACK_NUMBER_PREFIX_RE = re.compile(r"^\d+[\.\)\-_ ]+")
QUALITY_FALLBACK = {
    StreamQuality.FLAC: (StreamQuality.FLAC, StreamQuality.HIGH, StreamQuality.MID),
    StreamQuality.HIGH: (StreamQuality.HIGH, StreamQuality.MID),
    StreamQuality.MID: (StreamQuality.MID,),
}


def parse_playlist_id(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError(
            "Пустая ссылка. Пример: https://zvuk.com/playlist/14104378 "
            "или https://zvuk.com/favorites"
        )
    if value.isdigit():
        return value

    alias = value.casefold().strip().strip("/")
    if alias in FAVORITES_ALIASES:
        return FAVORITES_ID

    parsed = urlparse(value)
    if parsed.netloc and "zvuk.com" not in parsed.netloc.lower():
        raise ValueError(f"Ожидалась ссылка на zvuk.com, получено: {value}")

    path = parsed.path or ""
    if (
        FAVORITES_PATH_RE.match(path)
        or FAVORITES_PATH_RE.match("/" + value.strip("/"))
        or re.search(r"(?:^|/)(?:favorites|favourite)(?:/tracks)?/?$", value, re.IGNORECASE)
    ):
        return FAVORITES_ID

    match = PLAYLIST_ID_RE.search(path or value)
    if not match:
        raise ValueError(
            "Не удалось распознать источник. Примеры: "
            "https://zvuk.com/playlist/14104378 или https://zvuk.com/favorites"
        )
    return match.group(1)


def is_favorites_id(source_id: str) -> bool:
    return source_id == FAVORITES_ID


def parse_quality(value: str) -> StreamQuality:
    mapping = {
        "mid": StreamQuality.MID,
        "128": StreamQuality.MID,
        "high": StreamQuality.HIGH,
        "320": StreamQuality.HIGH,
        "flac": StreamQuality.FLAC,
    }
    key = value.strip().lower()
    if key not in mapping:
        raise argparse.ArgumentTypeError("Качество: mid, high или flac")
    return mapping[key]


def load_token_from_files(root: Path) -> Optional[str]:
    for name in TOKEN_FILES:
        path = root / name
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.upper().startswith("ZVUK_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
            if name == "token.txt":
                return line
    return None


def resolve_token(cli_token: Optional[str]) -> str:
    token = (cli_token or os.environ.get("ZVUK_TOKEN") or load_token_from_files(Path.cwd()) or "").strip()
    if not token:
        raise SystemExit(
            "Нет токена Zvuk.\n"
            "Как получить:\n"
            "  1. Войдите в https://zvuk.com в браузере (нужна подписка для high/flac).\n"
            "  2. Откройте https://zvuk.com/api/tiny/profile\n"
            "  3. Скопируйте поле token.\n"
            "Передайте его через --token, переменную ZVUK_TOKEN или файл .env / token.txt."
        )
    return token


def sanitize_filename(name: str, max_len: int = 120) -> str:
    name = UNSAFE_FILENAME_RE.sub("_", name).strip(" .")
    name = re.sub(r"\s+", " ", name)
    if not name:
        name = "track"
    return name[:max_len]


def extension_for(url: str, quality: StreamQuality) -> str:
    lowered = url.lower()
    if "streamfl" in lowered or quality is StreamQuality.FLAC:
        return ".flac"
    return ".mp3"


def track_label(track: SimpleTrack) -> str:
    artists = track.get_artists_str()
    title = track.title or track.id
    if artists:
        return f"{artists} - {title}"
    return title


def build_client(token: str, timeout: float) -> Client:
    # 1 запрос в секунду на уровне клиента; между треками дополнительно спим дольше.
    return Client(token=token, timeout=timeout, rate_limit=1)


def fetch_playlist_tracks(client: Client, playlist_id: str, page_size: int, delay: float) -> List[SimpleTrack]:
    tracks: List[SimpleTrack] = []
    offset = 0
    while True:
        page = client.get_playlist_tracks(playlist_id, limit=page_size, offset=offset)
        if not page:
            break
        tracks.extend(page)
        count = len(page)
        if count < page_size - 10:  # sometimes Zvuk returns less than limit
            break
        offset += count
        time.sleep(delay)
    return tracks


def _track_id(track: Any) -> str:
    return str(getattr(track, "id", "") or "").strip()


def fetch_track_details(client: Client, track_ids: Sequence[str], delay: float) -> List[Any]:
    """Метаданные треков. Если большая пачка пустая, дробим её пополам."""
    if not track_ids:
        return []
    detailed = with_retries(lambda ids=list(track_ids): client.get_tracks(ids)) or []
    if detailed or len(track_ids) == 1:
        return list(detailed)
    time.sleep(delay)
    mid = max(1, len(track_ids) // 2)
    left = fetch_track_details(client, track_ids[:mid], delay)
    time.sleep(delay)
    right = fetch_track_details(client, track_ids[mid:], delay)
    return left + right


def fetch_favorite_tracks(client: Client, page_size: int, delay: float) -> List[Any]:
    """Лайкнутые треки: сначала ID из коллекции, затем названия пачками."""
    print("  запрашиваю список лайкнутых треков...")
    liked = with_retries(client.get_liked_tracks) or []
    track_ids: List[str] = []
    seen = set()
    for item in liked:
        track_id = _track_id(item)
        if not track_id or track_id in seen:
            continue
        seen.add(track_id)
        track_ids.append(track_id)

    print(f"  в избранном {len(track_ids)} треков, загружаю названия...")
    if track_ids:
        time.sleep(delay)
    batch_size = max(1, min(page_size, GET_TRACKS_BATCH_SIZE))
    tracks: List[Any] = []
    for offset in range(0, len(track_ids), batch_size):
        batch_ids = track_ids[offset : offset + batch_size]
        detailed = fetch_track_details(client, batch_ids, delay)
        by_id = {}
        for track in detailed:
            track_id = _track_id(track)
            if track_id and track_id not in by_id:
                by_id[track_id] = track
        for track_id in batch_ids:
            tracks.append(by_id.get(track_id) or SimpleTrack(id=track_id))
        loaded = min(offset + len(batch_ids), len(track_ids))
        print(f"  ... {loaded}/{len(track_ids)}")
        if loaded < len(track_ids):
            time.sleep(delay)
    return tracks


def sleep_after_error(seconds: float, reason: str) -> None:
    print(f"  пауза {seconds:.0f} с ({reason})")
    time.sleep(seconds)


def with_retries(action, *, attempts: int = 3, wait: float = 45.0):
    last_error: Optional[BaseException] = None
    for attempt in range(1, attempts + 1):
        try:
            return action()
        except BotDetectedError as exc:
            last_error = exc
            if attempt == attempts:
                break
            sleep_after_error(wait, f"антибот, попытка {attempt}/{attempts}")
        except RateLimitError as exc:
            last_error = exc
            if attempt == attempts:
                break
            sleep_after_error(float(exc.retry_after or wait), f"лимит запросов, попытка {attempt}/{attempts}")
        except TimedOutError as exc:
            last_error = exc
            if attempt == attempts:
                break
            sleep_after_error(wait, f"таймаут, попытка {attempt}/{attempts}")
    assert last_error is not None
    raise last_error


def pick_stream(client: Client, track_id: str, quality: StreamQuality):
    last_error: Optional[BaseException] = None
    for candidate in QUALITY_FALLBACK[quality]:
        try:
            stream = with_retries(lambda q=candidate: client.get_direct_stream_url(track_id, q))
        except (BotDetectedError, RateLimitError, TimedOutError) as exc:
            last_error = exc
            continue
        if stream and stream.stream:
            return stream, candidate
    if last_error:
        raise last_error
    return None, quality


def download_file(client: Client, url: str, destination: Path) -> None:
    tmp_path = destination.with_suffix(destination.suffix + ".part")
    if tmp_path.exists():
        tmp_path.unlink()
    with_retries(lambda: client._request.download(url, str(tmp_path)))
    tmp_path.replace(destination)


def is_usable_audio(path: Path) -> bool:
    if not path.is_file() or path.suffix.lower() not in AUDIO_SUFFIXES:
        return False
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def normalized_stem(stem: str) -> str:
    return sanitize_filename(TRACK_NUMBER_PREFIX_RE.sub("", stem)).casefold()


def stem_matches_label(stem: str, label: str) -> bool:
    suffix_label = sanitize_filename(label)
    if stem == suffix_label or stem.endswith(label) or stem.endswith(suffix_label):
        return True
    return normalized_stem(stem) == normalized_stem(label)


def find_existing(target_dir: Path, label: str) -> Optional[Path]:
    for path in target_dir.glob("*"):
        if is_usable_audio(path) and stem_matches_label(path.stem, label):
            return path
    return None


def resolve_extra_sources(paths: Optional[Sequence[Path]]) -> List[Path]:
    resolved: List[Path] = []
    for raw in paths or []:
        folder = raw.expanduser()
        if not folder.is_dir():
            raise SystemExit(f"Папка --extra-sources не найдена: {folder}")
        resolved.append(folder)
    return resolved


def collect_extra_source_files(sources: Sequence[Path]) -> List[Path]:
    files: List[Path] = []
    seen = set()
    for source in sources:
        for path in source.rglob("*"):
            if not is_usable_audio(path):
                continue
            key = path.resolve()
            if key in seen:
                continue
            seen.add(key)
            files.append(path)
    return files


def find_extra_source(files: Sequence[Path], label: str) -> Optional[Path]:
    for path in files:
        if stem_matches_label(path.stem, label):
            return path
    return None


def copy_local_track(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve() == destination.resolve():
        return
    shutil.copy2(source, destination)


@dataclass
class PlaylistResult:
    playlist_id: str
    title: str
    ok: int = 0
    copied: int = 0
    skipped: int = 0
    failed: int = 0
    error: Optional[str] = None


def unique_playlist_refs(refs: Sequence[str]) -> List[str]:
    seen = set()
    unique: List[str] = []
    for ref in refs:
        playlist_id = parse_playlist_id(ref)
        if playlist_id in seen:
            print(f"Пропускаю повтор: {ref}")
            continue
        seen.add(playlist_id)
        unique.append(ref)
    return unique


def download_tracks(
    client: Client,
    tracks: Sequence[Any],
    result: PlaylistResult,
    target_dir: Path,
    quality: StreamQuality,
    delay: float,
    skip_existing: bool,
    numerate_songs: bool = True,
    extra_files: Optional[Sequence[Path]] = None,
) -> PlaylistResult:
    print(f"{result.title}: {len(tracks)} треков → {target_dir}")
    width = max(2, len(str(len(tracks))))
    extra_files = extra_files or []

    for index, track in enumerate(tracks, start=1):
        prefix = f"{index:0{width}d}"
        label = track_label(track)
        print(f"[{prefix}/{len(tracks)}] {label}")

        existing = find_existing(target_dir, label)
        if skip_existing and existing is not None:
            print(f"  уже есть: {existing.name}")
            result.skipped += 1
            continue

        local_copy = None if existing is not None else find_extra_source(extra_files, label)
        if local_copy is not None:
            filename = sanitize_filename(f"{prefix}. {label}" if numerate_songs else label) + local_copy.suffix.lower()
            destination = target_dir / filename
            try:
                copy_local_track(local_copy, destination)
            except Exception as exc:
                print(f"  ошибка копирования: {exc}")
                result.failed += 1
                continue
            print(f"  скопировано из {local_copy}: {destination.name}")
            result.copied += 1
            continue

        try:
            stream, used_quality = pick_stream(client, track.id, quality)
        except UnauthorizedError:
            raise SystemExit("Токен отклонён. Проверьте ZVUK_TOKEN и подписку.")
        except Exception as exc:
            print(f"  не удалось получить ссылку: {exc}")
            result.failed += 1
            time.sleep(delay)
            continue

        if stream is None:
            print("  нет прямой ссылки на файл (нужна подписка или трек недоступен)")
            result.failed += 1
            time.sleep(delay)
            continue

        filename = sanitize_filename(f"{prefix}. {label}" if numerate_songs else label) + extension_for(stream.stream, used_quality)
        destination = target_dir / filename
        if destination.exists() and not skip_existing:
            destination.unlink()
        time.sleep(delay)
        try:
            download_file(client, stream.stream, destination)
        except Exception as exc:
            print(f"  ошибка скачивания: {exc}")
            result.failed += 1
            time.sleep(delay)
            continue

        print(f"  сохранено ({used_quality.value}): {destination.name}")
        result.ok += 1
        time.sleep(delay)

    print(
        f"«{result.title}»: скачано {result.ok}, "
        f"скопировано {result.copied}, пропущено {result.skipped}, ошибок {result.failed}"
    )
    return result


def download_favorites(
    client: Client,
    output_dir: Path,
    quality: StreamQuality,
    delay: float,
    page_size: int,
    skip_existing: bool,
    numerate_songs: bool = True,
    extra_files: Optional[Sequence[Path]] = None,
) -> PlaylistResult:
    result = PlaylistResult(playlist_id=FAVORITES_ID, title=FAVORITES_TITLE)
    print("Избранное: запрашиваю метаданные...")
    tracks = fetch_favorite_tracks(client, page_size, delay)
    if not tracks:
        result.error = "нет треков"
        print("  в избранном нет треков, пропускаю")
        return result

    folder_name = sanitize_filename(FAVORITES_TITLE)
    target_dir = output_dir / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)
    return download_tracks(
        client=client,
        tracks=tracks,
        result=result,
        target_dir=target_dir,
        quality=quality,
        delay=delay,
        skip_existing=skip_existing,
        numerate_songs=numerate_songs,
        extra_files=extra_files,
    )


def download_playlist(
    client: Client,
    playlist_ref: str,
    output_dir: Path,
    quality: StreamQuality,
    delay: float,
    page_size: int,
    skip_existing: bool,
    numerate_songs: bool = True,
    extra_files: Optional[Sequence[Path]] = None,
) -> PlaylistResult:
    playlist_id = parse_playlist_id(playlist_ref)
    if is_favorites_id(playlist_id):
        return download_favorites(
            client=client,
            output_dir=output_dir,
            quality=quality,
            delay=delay,
            page_size=page_size,
            skip_existing=skip_existing,
            numerate_songs=numerate_songs,
            extra_files=extra_files,
        )

    result = PlaylistResult(playlist_id=playlist_id, title=playlist_id)

    print(f"Плейлист {playlist_id}: запрашиваю метаданные...")
    playlist = with_retries(lambda: client.get_playlist(playlist_id))
    if playlist is None:
        result.error = "не найден"
        print(f"  плейлист {playlist_id} не найден, пропускаю")
        return result

    result.title = playlist.title or playlist_id
    folder_name = sanitize_filename(result.title or f"playlist_{playlist_id}")
    target_dir = output_dir / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)

    time.sleep(delay)
    tracks = fetch_playlist_tracks(client, playlist_id, page_size, delay)
    if not tracks:
        tracks = list(playlist.tracks or [])
    if not tracks:
        result.error = "нет треков"
        print("  в плейлисте нет треков, пропускаю")
        return result

    return download_tracks(
        client=client,
        tracks=tracks,
        result=result,
        target_dir=target_dir,
        quality=quality,
        delay=delay,
        skip_existing=skip_existing,
        numerate_songs=numerate_songs,
        extra_files=extra_files,
    )


def download_playlists(
    playlist_refs: Sequence[str],
    token: str,
    output_dir: Path,
    quality: StreamQuality,
    timeout: float,
    delay: float,
    page_size: int,
    skip_existing: bool,
    numerate_songs: bool = True,
    extra_sources: Optional[Sequence[Path]] = None,
) -> List[PlaylistResult]:
    refs = unique_playlist_refs(playlist_refs)
    extra_dirs = resolve_extra_sources(extra_sources)
    extra_files = collect_extra_source_files(extra_dirs)
    if extra_dirs:
        print(f"Дополнительные источники: {len(extra_files)} непустых аудиофайлов")
    client = build_client(token, timeout)
    results: List[PlaylistResult] = []

    for index, playlist_ref in enumerate(refs, start=1):
        source_id = parse_playlist_id(playlist_ref)
        kind = "Избранное" if is_favorites_id(source_id) else "Плейлист"
        print(f"\n=== {kind} {index}/{len(refs)}: {playlist_ref} ===")
        try:
            result = download_playlist(
                client=client,
                playlist_ref=playlist_ref,
                output_dir=output_dir,
                quality=quality,
                delay=delay,
                page_size=page_size,
                skip_existing=skip_existing,
                numerate_songs=numerate_songs,
                extra_files=extra_files,
            )
        except UnauthorizedError:
            raise
        except Exception as exc:
            playlist_id = parse_playlist_id(playlist_ref)
            title = FAVORITES_TITLE if is_favorites_id(playlist_id) else playlist_id
            result = PlaylistResult(
                playlist_id=playlist_id,
                title=title,
                error=str(exc),
            )
            print(f"  ошибка {kind.lower()} {playlist_id}: {exc}")
        results.append(result)
        if index < len(refs):
            time.sleep(delay)

    print("\n=== Итого ===")
    for result in results:
        status = result.error or (
            f"скачано {result.ok}, скопировано {result.copied}, "
            f"пропущено {result.skipped}, ошибок {result.failed}"
        )
        print(f"{result.title} ({result.playlist_id}): {status}")
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Скачать плейлисты или избранное с zvuk.com "
            "(мало запросов, длинные паузы)."
        )
    )
    parser.add_argument(
        "playlists",
        nargs="+",
        metavar="SOURCE",
        help=(
            "Ссылка или ID плейлиста, либо избранное "
            "(https://zvuk.com/favorites); можно указать несколько через пробел"
        ),
    )
    parser.add_argument("--token", help="Токен авторизации (иначе ZVUK_TOKEN / .env / token.txt)")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path(DEFAULT_OUTPUT),
        help=f"Каталог для сохранения (по умолчанию {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "-q",
        "--quality",
        type=parse_quality,
        default=StreamQuality.HIGH,
        help="mid (128), high (320) или flac",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"Таймаут HTTP в секундах (по умолчанию {DEFAULT_TIMEOUT:.0f})",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help=f"Пауза между запросами/треками в секундах (по умолчанию {DEFAULT_DELAY:.0f})",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_PAGE_SIZE,
        help=f"Сколько треков брать за один запрос метаданных (по умолчанию {DEFAULT_PAGE_SIZE})",
    )
    parser.add_argument(
        "--numerate-songs",
        action="store_true",
        help="Добавлять ли номер песни в начало её названия",
    )
    parser.add_argument(
        "--no-skip-existing",
        action="store_true",
        help="Качать заново даже если файл уже есть",
    )
    parser.add_argument(
        "--extra-sources",
        action="append",
        type=Path,
        default=[],
        metavar="DIR",
        help="Папка с уже имеющимися песнями; флаг можно указать несколько раз",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    token = resolve_token(args.token)
    try:
        download_playlists(
            playlist_refs=args.playlists,
            token=token,
            output_dir=args.output,
            quality=args.quality,
            timeout=args.timeout,
            delay=args.delay,
            page_size=max(1, args.page_size),
            skip_existing=not args.no_skip_existing,
            numerate_songs=args.numerate_songs,
            extra_sources=args.extra_sources,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
