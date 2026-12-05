# Визуальные материалы и скриншоты «Чат БК»

В каталоге `docs/screenshots/` и корне `docs/` хранятся 14 графических ассетов, используемых в [`README.md`](../../README.md), руководстве [`docs/INSTRUCTION.md`](../INSTRUCTION.md) и на лендинге GitHub Pages [`docs/index.html`](../index.html).

## Список файлов (14 ассетов)

### Интерфейс программы (реальные скриншоты, 2× HiDPI)

| Файл | Назначение |
| :--- | :--- |
| `docs/screenshots/chatbk-main-light.png` | Главное окно **Чат БК** в светлой теме: список чатов, медиа, ответы, реакции, опросы. |
| `docs/screenshots/chatbk-main-dark.png` | Главное окно **Чат БК** в тёмной теме (используется также в `<picture>` для `prefers-color-scheme: dark`). |
| `docs/screenshots/chatbk-import.png` | Модальное окно импорта: перетаскивание архивов, путь с диска для больших экспортов и встроенные подсказки. |
| `docs/screenshots/chatbk-phone-qr.png` | Модальное окно **«Загрузка с телефона по Wi-Fi»** на компьютере с QR-кодом, локальной ссылкой и таймером на 15 минут. |
| `docs/screenshots/chatbk-phone-mobile.png` | Мобильная страница отправки экспорта (`phone.html`, viewport 390×844) с подсказкой в 3 шага. |
| `docs/screenshots/chatbk-search.png` | Панель полнотекстового поиска (`ё = е`) с подсветкой совпадений и фильтрами по автору, дате и типу вложений. |
| `docs/screenshots/chatbk-merge.png` | Модальное окно объединения чатов WhatsApp + Telegram с автопредложениями и таблицей сопоставления авторов. |
| `docs/screenshots/chatbk-stats.png` | Модальное окно статистики переписки: общие метрики, графики по участникам, дням, часам суток и частые слова. |
| `docs/screenshots/chatbk-export.png` | Модальное окно экспорта: портативный офлайн-архив HTML + экспорт одного чата в PDF, TXT и CSV. |
| `docs/screenshots/chatbk-portable.png` | Сгенерированный портативный офлайн-архив, открытый напрямую в браузере через `file://`. |

### Схемы шагов экспорта из мессенджеров

| Файл | Назначение |
| :--- | :--- |
| `docs/screenshots/guide-whatsapp-android.png` | Схема шагов экспорта чата из WhatsApp на Android. |
| `docs/screenshots/guide-whatsapp-ios.png` | Схема шагов экспорта чата из WhatsApp на iPhone (iOS). |
| `docs/screenshots/guide-telegram-desktop.png` | Схема шагов экспорта чатов из Telegram Desktop в формате **Машиночитаемый JSON**. |

### OpenGraph и превью репозитория

| Файл | Назначение |
| :--- | :--- |
| `docs/social-preview.png` | Баннер превью `1280×640` для GitHub Social Preview, OpenGraph (`og:image`) и Twitter Card. |

---

## Как перегенерировать все скриншоты

Скриншоты снимаются автоматически на синтетическом демонстрационном наборе данных (без реальных личных переписок) через локально запущенный сервер **Чат БК** и headless Playwright Chromium:

```bash
python scripts/capture_screenshots.py
```

Скрипт создаёт временную базу данных, снимает все 14 PNG-файлов в `docs/screenshots/` и `docs/social-preview.png`, после чего полностью удаляет временные файлы.
