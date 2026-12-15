#!/usr/bin/env python3
"""Минималистичный ИИ-агент: tool-calling loop + стриминг.
Ноль зависимостей (только stdlib). Любой OpenAI-совместимый API.

Конфиг: <репо>/kissa.json (рядом со скриптом; AGENT_CONFIG — другой путь;
        если нет — ~/.kissa.json)
Env (имеют приоритет над конфигом):
  AGENT_BASE_URL       (по умолчанию https://api.openai.com/v1)
  AGENT_API_KEY
  AGENT_MODEL          (по умолчанию gpt-4o-mini)
  AGENT_MAX_STEPS      (по умолчанию 20)
  AGENT_THINKING=0     — выключить вывод "мыслей" thinking-моделей
  AGENT_REASONING_MODE — режим рассуждения: "thinking" (reasoning_content, по умолч.)
                         или "content" (<think>...</think> в content)
  AGENT_CONFIG=/путь   — другой файл конфига
  AGENT_SKILLS=/путь   — каталог скилов (по умолчанию <репо>/skills;
                          скилл = папка <имя>/SKILL.md: frontmatter name/description
                          + пошаговые инструкции, агент читает через load_skill)

MCP (без зависимостей, JSON-RPC 2.0). Ключ конфига mcp_servers:
  "mcp_servers": {
    "<имя>":  {"command": "python3", "args": ["examples/mcp-server-test.py"]},  # stdio
    "<имя2>": {"url": "http://127.0.0.1:9000/mcp", "headers": {}}               # HTTP
  }
Относительные command/args/cwd разрешаются от каталога файла конфига.
Инструменты регистрируются как <имя>_<tool>, например fs_read, test_add.

Запуск:
  python kissa.py "задача"          # one-shot
  python kissa.py                   # режим чата (память сохраняется)
  python kissa.py "задача" --no-thinking
"""
import atexit
import fnmatch
import json
import os
import re
import select
import subprocess
import sys
import threading
import time
import urllib.request


# ---------- редактирование строки в чате: стрелки, Ctrl, история (readline) ----------
try:
    import readline
except ImportError:
    readline = None

if readline:
    _HIST_FILE = os.path.expanduser(
        os.environ.get("AGENT_HISTORY") or "~/.kissa_history")
    try:
        readline.read_history_file(_HIST_FILE)
    except Exception:
        pass


def _save_history() -> None:
    if readline:
        try:
            readline.write_history_file(_HIST_FILE)
        except Exception:
            pass


def _completer(text, state):
    """Tab-дополнение: /команды и имена скилов."""
    if state == 0:
        _completer.matches = [c for c in ("/quit", "/exit", *SKILLS)
                              if c.startswith(text)]
    try:
        return _completer.matches[state]
    except IndexError:
        return None


if readline:
    atexit.register(_save_history)

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CWD = os.getcwd()


def _load_cfg():
    """AGENT_CONFIG → <репо>/kissa.json → ~/.kissa.json."""
    cands = ([os.environ["AGENT_CONFIG"]] if "AGENT_CONFIG" in os.environ
             else [os.path.join(_SCRIPT_DIR, "kissa.json"),
                   os.path.expanduser("~/.kissa.json")])
    for path in cands:
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            continue
    return {}


_F = _load_cfg()
CFG_DIR = os.path.dirname(os.path.abspath(
    os.environ.get("AGENT_CONFIG", os.path.join(_SCRIPT_DIR, "kissa.json"))))
BASE_URL = os.environ.get("AGENT_BASE_URL", _F.get("base_url", "https://api.openai.com/v1")).rstrip("/")
API_KEY = os.environ.get("AGENT_API_KEY", _F.get("api_key", ""))
MODEL = os.environ.get("AGENT_MODEL", _F.get("model", "gpt-4o-mini"))
MAX_STEPS = int(os.environ.get("AGENT_MAX_STEPS", _F.get("max_steps", "20")))
CFG = {"show_thinking": os.environ.get("AGENT_THINKING", "1") == "1"}
REASONING_MODE = os.environ.get("AGENT_REASONING_MODE", _F.get("reasoning_mode", "thinking"))
GRAY, RESET = ("\033[90m", "\033[0m") if sys.stdout.isatty() else ("", "")


# ---------- скилы (SKILL.md, прогрессивное раскрытие) ----------
SKILLS_DIR = os.path.expanduser(os.environ.get("AGENT_SKILLS")
                                or os.path.join(_SCRIPT_DIR, "skills"))


def _parse_skill_md(path: str) -> dict:
    """Имя/описание из frontmatter SKILL.md (--- name: ... ---)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception:
        return {}
    meta = {}
    if text.startswith("---"):
        end = text.find("\n---", 4)
        if end != -1:
            for line in text[4:end].splitlines():
                if ":" in line:
                    k, _, v = line.partition(":")
                    meta[k.strip()] = v.strip()
    return meta


def build_skills() -> dict:
    """Скан SKILLS_DIR/*/SKILL.md → {имя: {описание, путь}}."""
    skills = {}
    if os.path.isdir(SKILLS_DIR):
        for entry in sorted(os.listdir(SKILLS_DIR)):
            md = os.path.join(SKILLS_DIR, entry, "SKILL.md")
            if os.path.isfile(md):
                info = _parse_skill_md(md)
                skills[info.get("name") or entry] = {
                    "description": info.get("description") or "(no description)",
                    "path": md,
                    "dir": os.path.dirname(md)}
    return skills


SKILLS = build_skills()


SYSTEM = {"role": "system", "content": f"""You are a minimalist coding agent.
Complete the task through your tools, then give a short final answer in the user's language.

<tools>
- bash: run shell commands (ls/mv, git, ...); the catch-all
- read_file: inspect text files (offset/limit); inspect files with read_file, not cat/sed via bash
- write_file: new file or full rewrite
- edit_file: small changes / refactoring (exact text replacement)
- search: regex search (grep) over code and text
- load_skill: load a skill's instruction manual
MCP servers may add more tools, named <server>_<tool>.
</tools>

<rules>
- Batch independent tool calls in one response; chain dependent ones.
- Step budget: {MAX_STEPS} model replies (each may carry several tool calls).
- A tool result starting with "ERROR:" means that call failed — do not repeat it
  unchanged: fix the arguments or use a different tool.
- After changing files, verify the result when it matters (read_file/search/bash).
- Show file paths clearly in your final answer.
</rules>

<cwd>
{CWD}
</cwd>"""}

if SKILLS:
    SYSTEM["content"] += (
        "\n<skills>\n"
        "Check this list before a non-standard task and load the matching skill "
        "with load_skill. Relative paths inside a skill resolve against the skill "
        "directory shown next to its name.\n"
        + "\n".join(f"- {n} (dir: {s['dir']}): {s['description']}"
                    for n, s in SKILLS.items())
        + "\n</skills>")


# ---------- инструменты ----------
def bash(command: str) -> str:
    """Выполнить shell-команду и вернуть её вывод."""
    try:
        r = subprocess.run(command, shell=True, text=True,
                           capture_output=True, timeout=60)
        return (r.stdout + r.stderr).strip() or "[нет вывода]"
    except Exception as e:
        return f"ERROR: {e}"


_READ_LINES = 2000  # лимит строк за один read_file (без явного limit)


def read_file(path: str, offset: int = 1, limit: int = 0) -> str:
    """Прочитать файл с offset-й строки (нумерация с 1). Длинные файлы
    возвращает частями по _READ_LINES строк; при усечении в ответе
    будет пометка, с какого offset продолжить."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception as e:
        return f"ERROR: {e}"
    if "\0" in "".join(lines[:100]):
        return "ERROR: бинарный файл — read_file читает только текст"
    start = max(1, int(offset or 1)) - 1
    end = min(len(lines), start + (int(limit) if limit else _READ_LINES))
    text = "".join(lines[start:end])
    note = ""
    if end < len(lines):
        note = (f"\n[усечено: в файле {len(lines)} строк, осталось {len(lines) - end} "
                f"— продолжай с offset={end + 1}]")
    return text + note


def write_file(path: str, content: str) -> str:
    """Создать или перезаписать текстовый файл."""
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return f"записал {len(content)} символов в {path}"
    except Exception as e:
        return f"ERROR: {e}"


def edit_file(path: str, old_text: str = "", new_text: str = "",
              replace_all: bool = False, edits: list = None) -> str:
    """Точечно отредактировать файл: заменить точный текст old_text на new_text.
    old_text должна встречаться ровно 1 раз (иначе — ошибка; добавь контекст
    или replace_all=True). Несколько правок за один вызов — список
    edits=[{"old_text": ..., "new_text": ...}] (применяются по порядку,
    файл записывается только если все правки нашлись)."""
    if not edits and not old_text:
        return "ERROR: укажи old_text/new_text или edits=[...]"
    if edits:
        items = [{"old_text": e.get("old_text", ""),
                  "new_text": e.get("new_text", ""),
                  "replace_all": bool(e.get("replace_all"))} for e in edits]
    else:
        items = [{"old_text": old_text, "new_text": new_text,
                  "replace_all": bool(replace_all)}]
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            content = f.read()
    except Exception as e:
        return f"ERROR: {e}"
    total = 0
    for i, it in enumerate(items, 1):
        old, new, ra = it["old_text"], it["new_text"], it["replace_all"]
        if not old:
            return f"ERROR: правка {i}/{len(items)}: old_text не может быть пустой"
        n = content.count(old)
        if n == 0:
            return (f"ERROR: правка {i}/{len(items)}: old_text не найдена в файле "
                    f"(проверь точное совпадение, включая пробелы и отступы)")
        if n > 1 and not ra:
            return (f"ERROR: правка {i}/{len(items)}: old_text встречается {n} раз — "
                    f"добавь контекст (соседние строки), чтобы сделать её уникальной, "
                    f"или replace_all=True")
        content = content.replace(old, new, -1 if ra else 1)
        total += n if ra else 1
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception as e:
        return f"ERROR: {e}"
    return f"применено {len(items)} правок ({total} замен) в {path}"


_SEARCH_SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}


def search(pattern: str, path: str = ".", glob: str = "*",
           max_results: int = 100) -> str:
    """Поиск по файлам по regex (grep). path — файл или каталог (рекурсивно,
    пропуск .git/node_modules/__pycache__ и т.п.); glob — фильтр имён файлов
    ('*.py'); max_results — лимит числа совпадений (до 500). Формат: путь:строка: текст."""
    try:
        rx = re.compile(pattern)
    except re.error as e:
        return f"ERROR: некорректный regex: {e}"
    if not os.path.exists(path):
        return f"ERROR: нет пути {path}"
    cap = min(500, max(1, int(max_results or 100)))
    results = []

    def _files():
        if os.path.isfile(path):
            yield path
        else:
            for dirpath, dirnames, filenames in os.walk(path):
                dirnames[:] = [d for d in dirnames if d not in _SEARCH_SKIP]
                for fn in filenames:
                    if fnmatch.fnmatch(fn, glob or "*"):
                        yield os.path.join(dirpath, fn)

    for fp in _files():
        try:
            with open(fp, encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f, 1):
                    if "\0" in line:
                        break  # бинарный
                    if rx.search(line):
                        results.append(f"{fp}:{i}: {line.rstrip()[:200]}")
                        if len(results) >= cap:
                            return "\n".join(results) + f"\n[лимит {cap} результатов достигнут]"
        except Exception:
            continue
    return "\n".join(results) if results else "(совпадений нет)"


def load_skill(name: str) -> str:
    """Загрузить полную инструкцию скилла по имени (список скилов — в системном промпте);"""
    s = SKILLS.get(name)
    if not s:
        avail = ", ".join(SKILLS) or "(no skills)"
        return f"ERROR: skill '{name}' not found. Available: {avail}"
    try:
        with open(s["path"], encoding="utf-8") as f:
            text = f.read()
    except Exception as e:
        return f"ERROR: {e}"
    return f"[skill dir: {s['dir']}]\n{text}"


TOOL_FNS = {"bash": bash, "read_file": read_file, "write_file": write_file,
            "edit_file": edit_file, "search": search, "load_skill": load_skill}


def _tool(name: str, desc: str, props: dict, required: list) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required}}}


TOOLS = [
    _tool("bash", "Run a shell command and return its stdout/stderr.",
          {"command": {"type": "string"}}, ["command"]),
    _tool("read_file", "Read a text file (up to 2000 lines at a time; "
          "a note on truncation tells the offset to continue from).",
          {"path": {"type": "string"},
           "offset": {"type": "integer", "description": "start line, 1-based (default 1)"},
           "limit": {"type": "integer", "description": "max lines to read"}},
          ["path"]),
    _tool("write_file", "Create a new file or fully rewrite an existing one. "
          "For small changes use edit_file instead.",
          {"path": {"type": "string"}, "content": {"type": "string"}},
          ["path", "content"]),
    _tool("edit_file", "Surgically edit a file (refactoring): replace the exact text "
          "old_text with new_text. old_text must occur exactly once (add surrounding "
          "context to make it unique, or set replace_all). Several edits in one call: "
          "edits=[{old_text, new_text}] applied in order; the file is written only if "
          "all edits are found.",
          {"path": {"type": "string"},
           "old_text": {"type": "string"},
           "new_text": {"type": "string"},
           "replace_all": {"type": "boolean", "description": "replace all occurrences"},
           "edits": {"type": "array",
                     "description": "list of {old_text, new_text} applied in order",
                     "items": {"type": "object",
                                "properties": {"old_text": {"type": "string"},
                                               "new_text": {"type": "string"},
                                               "replace_all": {"type": "boolean"}},
                                "required": ["old_text", "new_text"]}}},
          ["path"]),
    _tool("search", "Regex search inside files (grep). A directory is searched "
          "recursively (skips .git/node_modules/__pycache__ etc.); glob filters file names.",
          {"pattern": {"type": "string"},
           "path": {"type": "string", "description": "file or directory, default ."},
           "glob": {"type": "string", "description": "file-name filter, default *"},
           "max_results": {"type": "integer", "description": "cap on matches, default 100"}},
          ["pattern"]),
    _tool("load_skill", "Load the full instruction manual of a skill by name "
          "(skill list with descriptions is in the system prompt).",
          {"name": {"type": "string"}}, ["name"]),
]


# ---------- MCP (Model Context Protocol): JSON-RPC 2.0, без зависимостей ----------
# stdio: сервер-подпроцесс, сообщения — NDJSON-строки в stdin/stdout.
# http:  streamable HTTP — POST JSON-RPC, ответ JSON или SSE-поток.
# Инструменты подключаются с префиксом <имя_сервера>_<tool>.

MCP_SERVERS = []


def _mcp_content_text(res) -> str:
    """Результат tools/call → текст для агента (текстовые блоки склеиваются)."""
    if not res:
        return "[нет вывода]"
    parts = []
    for c in res.get("content") or []:
        parts.append(c.get("text", "") if c.get("type") == "text"
                     else f"[{c.get('type', '?')}]" if isinstance(c, dict) else str(c))
    text = "\n".join(p for p in parts if p).strip() or "[нет вывода]"
    return f"ERROR: {text}" if res.get("isError") else text


class McpStdio:
    """stdio-транспорт: subprocess + NDJSON. Чтение через select (таймауты)."""

    def __init__(self, name, cfg):
        self.name = name
        self._n = 0
        self._stderr_tail = []
        # относительные command/args/cwd — от каталога файла конфига
        base = CFG_DIR

        def _rel(p):
            if p and not os.path.isabs(p) and os.path.exists(os.path.join(base, p)):
                return os.path.join(base, p)
            return p

        self.proc = subprocess.Popen(
            [_rel(cfg["command"]), *map(_rel, cfg.get("args", []))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
            cwd=_rel(cfg.get("cwd")), env={**os.environ, **cfg.get("env", {})})
        threading.Thread(target=self._drain, daemon=True).start()
        MCP_SERVERS.append(self)

    def _drain(self):
        for line in self.proc.stderr:
            self._stderr_tail.append(line.rstrip())
            del self._stderr_tail[:-30]

    def _write(self, msg: dict):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _read_msg(self, timeout: float):
        """Одно JSON-сообщение от сервера; None при таймауте/EOF."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            ready, _, _ = select.select([self.proc.stdout], [], [], min(1.0, left))
            if ready:
                line = self.proc.stdout.readline()
                if not line:
                    return None
                line = line.strip()
                if line:
                    try:
                        return json.loads(line)
                    except Exception:
                        continue

    def request(self, method, params=None, timeout=30):
        self._n += 1
        rid = self._n
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        while True:
            msg = self._read_msg(timeout)
            if msg is None:
                raise RuntimeError(f"нет ответа ({timeout} c), stderr: {self._stderr_tail[-3:]!r}")
            if "method" in msg:
                # запрос сервера к клиенту — не поддерживаем; уведомления — игнор
                if msg.get("id") is not None:
                    self._write({"jsonrpc": "2.0", "id": msg["id"],
                                 "error": {"code": -32601, "message": "unsupported in kissa"}})
                continue
            if msg.get("id") != rid:
                continue
            if "error" in msg:
                raise RuntimeError(str(msg["error"]))
            return msg.get("result")

    def notify(self, method, params=None):
        self._write({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()

    def connect(self):
        self.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "kissa", "version": "1.0"}})
        self.notify("notifications/initialized")
        self.tools = (self.request("tools/list", {}) or {}).get("tools", [])

    def call_tool(self, name, args):
        return _mcp_content_text(self.request("tools/call",
                                              {"name": name, "arguments": args},
                                              timeout=120))


class McpHttp:
    """HTTP-транспорт (streamable): POST JSON-RPC, ответ JSON или SSE.
    Если сервер выдаёт Mcp-Session-Id — запоминаем и шлём дальше."""

    def __init__(self, name, cfg):
        self.name = name
        self.url = cfg["url"]
        self.headers = dict(cfg.get("headers") or {})
        self._n = 0
        self._session = cfg.get("session_id")

    def _post(self, payload, timeout=30):
        req = urllib.request.Request(
            self.url, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream",
                     **({} if not self._session else {"Mcp-Session-Id": self._session}),
                     **self.headers})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if sid := resp.headers.get("Mcp-Session-Id"):
                self._session = sid
            body = resp.read().decode("utf-8", "replace")
            if "text/event-stream" in resp.headers.get("Content-Type", ""):
                msgs = []
                for line in body.splitlines():
                    if line.startswith("data:"):
                        try:
                            msgs.append(json.loads(line[5:].strip()))
                        except Exception:
                            continue
                return msgs
            return [json.loads(body)] if body.strip() else []

    def request(self, method, params=None, timeout=30):
        self._n += 1
        rid = self._n
        for m in self._post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}, timeout):
            if m.get("id") == rid:
                if "error" in m:
                    raise RuntimeError(str(m["error"]))
                return m.get("result")
        raise RuntimeError(f"ответ id={rid} не найден в ответе сервера")

    def notify(self, method, params=None):
        try:
            self._post({"jsonrpc": "2.0", "method": method, "params": params or {}}, 15)
        except Exception as e:
            print(f"  MCP {self.name}: уведомление '{method}' не доставлено ({e})")

    def close(self):
        pass

    def connect(self):
        self.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "kissa", "version": "1.0"}})
        self.notify("notifications/initialized")
        self.tools = (self.request("tools/list", {}) or {}).get("tools", [])

    def call_tool(self, name, args):
        return _mcp_content_text(self.request("tools/call",
                                              {"name": name, "arguments": args},
                                              timeout=120))


def mcp_bootstrap() -> None:
    """Подключить MCP-серверы из конфига и зарегистрировать их инструменты."""
    for name, cfg in (_F.get("mcp_servers") or {}).items():
        try:
            srv = McpStdio(name, cfg) if "command" in cfg else McpHttp(name, cfg)
            srv.connect()
        except Exception as e:
            print(f"  MCP {name}: не подключился ({e}) — пропускаю")
            continue
        for t in srv.tools:
            tname = f"{name}_{t['name']}"
            schema = dict(t.get("inputSchema") or {})
            schema.setdefault("type", "object")
            schema.setdefault("properties", {})
            TOOLS.append(_tool(tname, t.get("description") or f"MCP-инструмент {t['name']} (сервер {name})",
                               schema["properties"], schema.get("required", [])))
            TOOL_FNS[tname] = (lambda n, s: lambda **kw: s.call_tool(n, kw))(t["name"], srv)
        print(f"  MCP {name}: {len(srv.tools)} инструментов: "
              f"{', '.join(t['name'] for t in srv.tools)}")


atexit.register(lambda: [s.close() for s in MCP_SERVERS])
mcp_bootstrap()


# ---------- LLM-стрим (SSE) ----------
def iter_delta_chunks(resp):
    """SSE-поток → генератор delta-словарей чанков. Игнорирует пустые строки,
    [DONE], SSE-комментарии/keep-alive и чанки без choices. Сбой JSON-строки —
    исключение (ловится вызывающим — ретраем)."""
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        data = line.removeprefix("data:").strip()
        if not data or data == "[DONE]":
            continue
        choices = json.loads(data).get("choices") or []
        if not choices:
            continue
        yield choices[0].get("delta") or {}


def accumulate_tool_call(calls: dict, tc: dict) -> None:
    """Склеить фрагмент tool_calls из чанка в calls (по index): в стриминге
    name/arguments приходят разбитыми по чанкам."""
    acc = calls.setdefault(tc.get("index", 0),
                           {"id": "", "name": "", "args": ""})
    acc["id"] = tc.get("id") or acc["id"]
    fn = tc.get("function") or {}
    acc["name"] += fn.get("name") or ""
    acc["args"] += fn.get("arguments") or ""


def finish_message(parts: list, calls: dict) -> dict:
    """Собрать итоговый message: склейка content, tool_calls по index
    (id, которого не было в стриме, генерируется call_<i>)."""
    msg = {"role": "assistant", "content": "".join(parts)}
    tcs = [{"id": c["id"] or f"call_{i}", "type": "function",
            "function": {"name": c["name"], "arguments": c["args"]}}
           for i, c in sorted(calls.items())]
    if tcs:
        msg["tool_calls"] = tcs
    return msg


class ThinkTagFilter:
    """Разбирает content-чанки на два потока: обычный текст и рассуждение
    внутри <think>...</think> (режим content). Хвост, который может быть
    началом тега, удерживается до следующего чанка — тег, разорванный
    границей чанков, не протечёт ни в один из потоков."""

    TAGS = ("<think>", "</think>")

    def __init__(self):
        self.buf = ""
        self.in_tag = False

    def _hold_tail(self, tag: str) -> int:
        """Длина самого длинного суффикса buf, являющегося префиксом tag."""
        for k in range(min(len(tag) - 1, len(self.buf)), 0, -1):
            if self.buf.endswith(tag[:k]):
                return k
        return 0

    def feed(self, chunk: str) -> tuple:
        """chunk → (обычный, рассуждение): текст вне тегов и внутри."""
        self.buf += chunk
        plain, reasoning = [], []
        while self.buf:
            tag = self.TAGS[1] if self.in_tag else self.TAGS[0]
            i = self.buf.find(tag)
            if i != -1:
                (reasoning if self.in_tag else plain).append(self.buf[:i])
                self.buf = self.buf[i + len(tag):]
                self.in_tag = not self.in_tag
                continue
            sink = reasoning if self.in_tag else plain
            keep = self._hold_tail(tag)
            sink.append(self.buf[:len(self.buf) - keep])
            self.buf = self.buf[len(self.buf) - keep:]
            break
        return "".join(plain), "".join(reasoning)

    def flush(self) -> tuple:
        """Конец потока: остаток буфера — это хвост, который тегом не оказался,
        либо незакрытый <think> (всё до конца строки — рассуждение)."""
        tail, self.buf = self.buf, ""
        return ("", tail) if self.in_tag else (tail, "")


def llm(messages):
    """Постримеровать ответ. Текст печатается live; возвращается полный
    message dict (рассуждение в контекст не возвращается — только в обоих
    режимах печатается). Сбои сети/сервера: 3 попытки с паузой, дальше —
    мягкая остановка.

    REASONING_MODE:
    - "thinking": reasoning_content из delta (поточный)
    - "content":  рассуждение в content в формате <think>...</think>
    """
    payload = {"model": MODEL, "messages": messages, "tools": TOOLS, "stream": True}
    req = urllib.request.Request(
        f"{BASE_URL}/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {API_KEY}"},
        method="POST")
    last_err = None
    for attempt in range(1, 4):
        parts, calls, in_think = [], {}, False
        think_filter = ThinkTagFilter()  # буфер — на каждую попытку заново
        broken = False                   # уже что-то напечатано в этой попытке

        def emit(text: str, gray: bool = False) -> None:
            """Напечатать фрагмент, управляя серым цветом рассуждения."""
            nonlocal in_think, broken
            if not text:
                return
            if gray:
                if not in_think:
                    print(GRAY, end="", flush=True)
                    in_think = True
            elif in_think:
                print(RESET, end="", flush=True)
                in_think = False
            print(text, end="", flush=True)
            broken = True

        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                for delta in iter_delta_chunks(resp):
                    if REASONING_MODE == "thinking":
                        if chunk := delta.get("reasoning_content"):
                            if CFG["show_thinking"]:
                                emit(chunk, gray=True)
                        if chunk := delta.get("content"):
                            parts.append(chunk)
                            emit(chunk)
                    elif REASONING_MODE == "content":
                        if chunk := delta.get("content"):
                            plain, reasoning = think_filter.feed(chunk)
                            parts.append(plain)
                            emit(plain)
                            if CFG["show_thinking"]:
                                emit(reasoning, gray=True)
                    for tc in delta.get("tool_calls") or []:
                        accumulate_tool_call(calls, tc)
            # хвост content-режима: незакрытый <think> или остаток без тега
            if REASONING_MODE == "content":
                plain, reasoning = think_filter.flush()
                parts.append(plain)
                emit(plain)
                if CFG["show_thinking"]:
                    emit(reasoning, gray=True)
            if in_think:
                print(RESET, end="", flush=True)
            print()
            return finish_message(parts, calls)
        except Exception as e:
            last_err = e
            if broken:
                print()  # ретрай начинаем с новой строки
            if attempt < 3:
                print(f"  (сбой: {e} — повтор {attempt + 1}/3)", flush=True)
                time.sleep(3)
    print(f"  ERROR: {last_err} — запрос отменён")
    return {"role": "assistant", "content": ""}


# ---------- агентский цикл ----------
def _execute_call(c: dict) -> str:
    """Выполнить один tool_call из ответа модели. Битые аргументы (не-JSON,
    не-объект, лишние/чужие поля) не роняют цикл, а становятся ERROR: —
    модель увидит ошибку и исправит вызов."""
    name = c["function"]["name"]
    fn = TOOL_FNS.get(name)
    if not fn:
        return f"ERROR: неизвестный инструмент {name}"
    try:
        args = json.loads(c["function"].get("arguments") or "{}")
        if not isinstance(args, dict):
            raise ValueError("arguments должен быть JSON-объектом")
        return str(fn(**args))
    except json.JSONDecodeError as e:
        return f"ERROR: аргументы {name} — не разборный JSON: {e}"
    except TypeError as e:
        return f"ERROR: аргументы {name} не подходят: {e}"
    except Exception as e:
        return f"ERROR: {e}"


def run(task: str, history: list) -> None:
    history.append({"role": "user", "content": task})
    for step in range(1, MAX_STEPS + 1):
        msg = llm(history)
        calls = msg.get("tool_calls")
        if not calls:
            return
        history.append(msg)
        for c in calls:
            result = _execute_call(c)
            print(f"  шаг {step}: {c['function']['name']}"
                  f"({(c['function'].get('arguments') or '')[:120]})")
            print(f"  -> {result[:300]}")
            history.append({"role": "tool", "tool_call_id": c["id"],
                             "content": result})
    print("(достигнут лимит шагов)")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--no-thinking" in args:
        CFG["show_thinking"] = False
        args = [a for a in args if a != "--no-thinking"]
    if args:
        run(" ".join(args), [SYSTEM])
    else:
        history = [SYSTEM]
        if readline and sys.stdin.isatty():
            readline.set_completer(_completer)
            readline.parse_and_bind("tab: complete")
        print("минималистичный агент: чат, /quit — выход, Tab — автодополнение")
        while True:
            try:
                task = input("> ")
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if task in ("/quit", "/exit"):
                break
            if task.strip():
                run(task, history)
