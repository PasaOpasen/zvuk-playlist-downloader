# zvuk-downloader

Скачивает плейлисты с [zvuk.com](https://zvuk.com) по ссылке или ID. Треки качаются по одному, с длинным таймаутом и паузой между запросами.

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
python main.py 14104378 8081036 --quality flac
python main.py https://zvuk.com/playlist/14104378 -o music -q high --delay 8
```

Файлы пишутся в `downloads/<название плейлиста>/`. Уже скачанные треки пропускаются.

## Параметры

| Флаг | По умолчанию | Описание |
|------|--------------|----------|
| `-o`, `--output` | `downloads` | Каталог сохранения |
| `-q`, `--quality` | `high` | `mid` (128), `high` (320) или `flac` |
| `--timeout` | `120` | Таймаут HTTP, секунды |
| `--delay` | `5` | Пауза между запросами, секунды |
| `--page-size` | `100` | Треков метаданных за один запрос |
| `--no-skip-existing` | — | Качать заново, даже если файл уже есть |
| `--token` | — | Токен, если не задан через env/файл |
