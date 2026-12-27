# zvuk-downloader

Скачивает плейлисты и избранное с [zvuk.com](https://zvuk.com) по ссылке или ID. Треки качаются по одному, с длинным таймаутом и паузой между запросами.

Нужен аккаунт Zvuk. Для качества `high` (320 kbps) и `flac` — платная подписка.

## Установка

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

На Linux/macOS активация: `source .venv/bin/activate`.

## Токен

1. Войдите на [zvuk.com](https://zvuk.com) в браузере.
2. Откройте https://zvuk.com/api/tiny/profile
3. Скопируйте поле `token`.

Дальше любой из вариантов:

- переменная окружения `ZVUK_TOKEN`
- файл `.env` со строкой `ZVUK_TOKEN=...`
- файл `token.txt` с токеном в первой строке
- флаг `--token`

## Запуск

```bash
python main.py https://zvuk.com/playlist/14104378
python main.py https://zvuk.com/favorites
python main.py favorites --quality flac
python main.py 14104378 8081036 --quality flac
python main.py https://zvuk.com/playlist/14104378 -o music -q high --delay 8
python main.py https://zvuk.com/favorites --extra-sources ~/Music/old --extra-sources ~/Music/archive
```

Подходят ссылки `https://zvuk.com/playlist/<id>`, числовой ID плейлиста и избранное: `https://zvuk.com/favorites` или слово `favorites`. Избранное сохраняется в `downloads/Любимое/`. Список избранного запрашивается одним GraphQL-запросом вместе с названиями треков.

Если API отвечает 403, скрипт сначала проверяет токен и пытается обновить его через `/api/tiny/profile` или локальный `.env` / `token.txt`. Если токен живой, недоступный трек пропускается: так бывает у снятых с публикации записей.

Файлы пишутся в `downloads/<название плейлиста>/`. Уже скачанные треки пропускаются.

`--extra-sources` рекурсивно ищет непустые аудиофайлы в указанных папках. Если песня уже есть локально, скрипт копирует её в папку плейлиста и не скачивает. Если такой файл уже лежит в папке назначения, копирование не выполняется.

## Параметры

| Флаг | По умолчанию | Описание |
|------|--------------|----------|
| `-o`, `--output` | `downloads` | Каталог сохранения |
| `-q`, `--quality` | `high` | `mid` (128), `high` (320) или `flac` |
| `--timeout` | `120` | Таймаут HTTP, секунды |
| `--delay` | `5` | Пауза между запросами, секунды |
| `--page-size` | `100` | Треков метаданных за один запрос |
| `--no-skip-existing` | — | Качать заново, даже если файл уже есть |
| `--extra-sources` | — | Папка с уже имеющимися песнями; флаг можно указать несколько раз |
| `--token` | — | Токен, если не задан через env/файл |
