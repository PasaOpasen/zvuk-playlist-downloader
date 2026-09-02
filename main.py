#!/usr/bin/env python3
"""Скачивание плейлиста Zvuk по ссылке или ID.

Токен берётся из --token, переменной ZVUK_TOKEN или файла .env / token.txt.
К API ходим редко: треки плейлиста запрашиваются страницами, файлы качаются
по одному с большой паузой и длинным таймаутом.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence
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
UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
TOKEN_FILES = (".env", "token.txt")

DEFAULT_TIMEOUT = 120.0
DEFAULT_DELAY = 8.0
DEFAULT_PAGE_SIZE = 100
DEFAULT_OUTPUT = "downloads"
QUALITY_FALLBACK = {
    StreamQuality.FLAC: (StreamQuality.FLAC, StreamQuality.HIGH, StreamQuality.MID),
    StreamQuality.HIGH: (StreamQuality.HIGH, StreamQuality.MID),
    StreamQuality.MID: (StreamQuality.MID,),
}


def parse_playlist_id(value: str) -> str:
    value = value.strip()
    if value.isdigit():
        return value
    parsed = urlparse(value)
    if parsed.netloc and "zvuk.com" not in parsed.netloc.lower():
        raise ValueError(f"Ожидалась ссылка на zvuk.com, получено: {value}")
    match = PLAYLIST_ID_RE.search(parsed.path or value)
    if not match:
        raise ValueError(
            "Не удалось вытащить ID плейлиста. Пример: https://zvuk.com/playlist/14104378"
        )
    return match.group(1)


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
        if len(page) < page_size:
            break
        offset += page_size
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


def download_playlist(
    playlist_ref: str,
    token: str,
    output_dir: Path,
    quality: StreamQuality,
    timeout: float,
    delay: float,
    page_size: int,
    skip_existing: bool,
) -> None:
    playlist_id = parse_playlist_id(playlist_ref)
    client = build_client(token, timeout)

    print(f"Плейлист {playlist_id}: запрашиваю метаданные...")
    playlist = with_retries(lambda: client.get_playlist(playlist_id))
    if playlist is None:
        raise SystemExit(f"Плейлист {playlist_id} не найден.")

    folder_name = sanitize_filename(playlist.title or f"playlist_{playlist_id}")
    target_dir = output_dir / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)

    time.sleep(delay)
    tracks = fetch_playlist_tracks(client, playlist_id, page_size, delay)
    if not tracks:
        tracks = list(playlist.tracks or [])
    if not tracks:
        raise SystemExit("В плейлисте нет треков.")

    print(f"{playlist.title}: {len(tracks)} треков → {target_dir}")
    width = max(2, len(str(len(tracks))))

    ok = 0
    skipped = 0
    failed = 0

    for index, track in enumerate(tracks, start=1):
        prefix = f"{index:0{width}d}"
        label = track_label(track)
        print(f"[{prefix}/{len(tracks)}] {label}")

        existing = next(
            (
                path
                for path in target_dir.glob(f"{prefix}. *")
                if path.suffix.lower() in {".mp3", ".flac"}
            ),
            None,
        )
        if skip_existing and existing is not None:
            print(f"  уже есть: {existing.name}")
            skipped += 1
            continue

        try:
            stream, used_quality = pick_stream(client, track.id, quality)
        except UnauthorizedError:
            raise SystemExit("Токен отклонён. Проверьте ZVUK_TOKEN и подписку.")
        except Exception as exc:
            print(f"  не удалось получить ссылку: {exc}")
            failed += 1
            time.sleep(delay)
            continue

        if stream is None:
            print("  нет прямой ссылки на файл (нужна подписка или трек недоступен)")
            failed += 1
            time.sleep(delay)
            continue

        filename = sanitize_filename(f"{prefix}. {label}") + extension_for(stream.stream, used_quality)
        destination = target_dir / filename
        time.sleep(delay)
        try:
            download_file(client, stream.stream, destination)
        except Exception as exc:
            print(f"  ошибка скачивания: {exc}")
            failed += 1
            time.sleep(delay)
            continue

        print(f"  сохранено ({used_quality.value}): {destination.name}")
        ok += 1
        time.sleep(delay)

    print(f"Готово: скачано {ok}, пропущено {skipped}, ошибок {failed}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Скачать плейлист с zvuk.com (мало запросов, длинные паузы)."
    )
    parser.add_argument(
        "playlist",
        nargs="?",
        default="https://zvuk.com/playlist/14104378",
        help="Ссылка или ID плейлиста",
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
        "--no-skip-existing",
        action="store_true",
        help="Качать заново даже если файл уже есть",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    token = resolve_token(args.token)
    try:
        download_playlist(
            playlist_ref=args.playlist,
            token=token,
            output_dir=args.output,
            quality=args.quality,
            timeout=args.timeout,
            delay=args.delay,
            page_size=max(1, args.page_size),
            skip_existing=not args.no_skip_existing,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
