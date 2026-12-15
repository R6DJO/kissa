# kissa

Минималистичный ИИ-агент: tool-calling loop + стриминг. **Ноль зависимостей** (только Python stdlib). Работает с любым OpenAI-совместимым API.

## Возможности

- **Встроенные инструменты**: `bash`, `read_file` (offset/limit, длинные файлы — частями), `write_file`, `edit_file` (точечная замена текста, рефакторинг), `search` (grep по regex), `load_skill`.
- **Скилы** (прогрессивное раскрытие): каталог `skills/<имя>/SKILL.md` — в промпте только описания, полная инструкция подгружается агентом через `load_skill`.
- **MCP-серверы** (без зависимостей, JSON-RPC 2.0): stdio (subprocess + NDJSON) и HTTP (urllib, JSON/SSE). Инструменты серверов подключаются как `<сервер>_<tool>`.

## Быстрый старт

```bash
cp kissa.json.example kissa.json   # и впишите base_url/api_key/model
python3 kissa.py "задача"               # one-shot
python3 kissa.py                        # чат (память в рамках сессии)
python3 kissa.py "задача" --no-thinking # без стрима «мыслей»
```

## Конфиг (`kissa.json` рядом со скриптом)

```json
{
  "base_url": "http://192.168.10.109:30000/v1",
  "api_key": "none",
  "model": "qwen3.8-27b",
  "max_steps": 20,
  "mcp_servers": {
    "test":   {"command": "python3", "args": ["examples/mcp-server-test.py"]},
    "remote": {"url": "http://127.0.0.1:9000/mcp", "headers": {}}
  }
}
```

Приоритет: env-переменные > файл. Если рядом со скриптом конфига нет — читается `~/.kissa.json`.
`AGENT_CONFIG=/путь` — альтернативный файл. Относительные `command`/`args`/`cwd` в `mcp_servers`
разрешаются от каталога файла конфига.

| Переменная | Назначение |
|---|---|
| `AGENT_BASE_URL`, `AGENT_API_KEY`, `AGENT_MODEL` | адрес/ключ/модель |
| `AGENT_MAX_STEPS` | лимит шагов tool-calling цикла |
| `AGENT_THINKING=0` | не печатать reasoning-стрим |
| `AGENT_REASONING_MODE` | `thinking` (`reasoning_content` в стриме, по умолч.) или `content` (`<think>…</think>` внутри content) |
| `AGENT_SKILLS=/путь` | другой каталог скилов (по умолчанию `./skills`) |

> Агент выполняет `bash`-команды из ответа модели **без подтверждения** —
> запускайте его в доверенной среде (контейнер/VM) или с осторожностью.

## Скилы

Скилл = папка `skills/<имя>/SKILL.md`:

```markdown
---
name: git-report
description: Отчёт по git-репозиторию — changelog, статистика. Использовать, когда просят описать историю репозитория.
---
# Пошаговая инструкция
1. ...
```

`description` — ключевое: по нему модель решает, нужен ли скилл. Скрипты скилла кладите в его папку
и ссылайтесь из `SKILL.md` (выполняются через `bash`): `load_skill` сообщает каталог скилла,
относительные пути в инструкции резолвятся от него.

## MCP

Стандартный MCP-сервер (stdio, NDJSON) подключается через `mcp_servers`, см. пример в README-шаблоне
конфига. Для теста — примерный сервер: `examples/mcp-server-test.py` (инструменты `echo`, `add`).
`tools/mcp-client.mjs` — Node-клиент для отладки MCP-серверов (нужен только node; команда сервера — аргументы).

## Тесты

```bash
python3 -m pytest tests/ -q             # или по отдельности:
python3 tests/test_tools.py             # файловые инструменты без LLM
python3 tests/test_stream.py            # SSE-парсер и сборка tool_calls
bash tests/make-skill-repo.sh          # временный git-репо с 4 коммитами (в ./agent-test-repo)
python3 kissa.py "Составь отчёт по git-репозиторию $(pwd)/agent-test-repo"
python3 -c "import kissa; print(kissa.TOOL_FNS['test_add'](a=2, b=40))"   # MCP без LLM
```
