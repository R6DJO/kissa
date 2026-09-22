#!/usr/bin/env python3
"""Минималистичный ИИ-агент: tool-calling loop + стриминг.
Ноль зависимостей (только stdlib). Любой OpenAI-совместимый API.

Конфиг: <репо>/mini_agent.json (рядом со скриптом; AGENT_CONFIG — другой путь;
        если нет — ~/.mini_agent.json)
Env (имеют приоритет над конфигом):
  AGENT_BASE_URL       (по умолчанию https://api.openai.com/v1)
  AGENT_API_KEY
  AGENT_MODEL          (по умолчанию gpt-4o-mini)
  AGENT_MAX_STEPS      (по умолчанию 20)
  AGENT_THINKING=0     — выключить вывод "мыслей" thinking-моделей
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
  python mini_agent.py "задача"          # one-shot
  python mini_agent.py                   # режим чата (память сохраняется)
  python mini_agent.py "задача" --no-thinking
"""
import atexit
import json
import os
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
        os.environ.get("AGENT_HISTORY") or "~/.mini_agent_history")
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


def _load_cfg():
    """AGENT_CONFIG → <репо>/mini_agent.json → ~/.mini_agent.json."""
    cands = ([os.environ["AGENT_CONFIG"]] if "AGENT_CONFIG" in os.environ
             else [os.path.join(_SCRIPT_DIR, "mini_agent.json"),
                   os.path.expanduser("~/.mini_agent.json")])
    for path in cands:
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            continue
    return {}


_F = _load_cfg()
CFG_DIR = os.path.dirname(os.path.abspath(
    os.environ.get("AGENT_CONFIG", os.path.join(_SCRIPT_DIR, "mini_agent.json"))))
BASE_URL = os.environ.get("AGENT_BASE_URL", _F.get("base_url", "https://api.openai.com/v1")).rstrip("/")
API_KEY = os.environ.get("AGENT_API_KEY", _F.get("api_key", ""))
MODEL = os.environ.get("AGENT_MODEL", _F.get("model", "gpt-4o-mini"))
MAX_STEPS = int(os.environ.get("AGENT_MAX_STEPS", _F.get("max_steps", "20")))
CFG = {"show_thinking": os.environ.get("AGENT_THINKING", "1") == "1"}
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
                    "description": info.get("description") or "(без описания)",
                    "path": md}
    return skills


SKILLS = build_skills()


SYSTEM = {"role": "system", "content":
         "Ты — минималистичный агент. Выполняй задачу через инструменты. "
         "Отвечай на языке пользователя, в конце — краткий ответ."}

if SKILLS:
    SYSTEM["content"] += (
        "\n\nДоступные скилы (проверь, есть ли подходящий, перед нестандартной задачей,"
        " и загрузи его load_skill):\n" +
        "\n".join(f"- {n}: {s['description']}" for n, s in SKILLS.items()))


# ---------- инструменты ----------
def bash(command: str) -> str:
    """Выполнить shell-команду и вернуть её вывод."""
    try:
        r = subprocess.run(command, shell=True, text=True,
                           capture_output=True, timeout=60)
        return (r.stdout + r.stderr).strip() or "[нет вывода]"
    except Exception as e:
        return f"ERROR: {e}"


def read_file(path: str) -> str:
    """Прочитать текстовый файл и вернуть его содержимое."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception as e:
        return f"ERROR: {e}"


def write_file(path: str, content: str) -> str:
    """Создать или перезаписать текстовый файл."""
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return f"записал {len(content)} символов в {path}"
    except Exception as e:
        return f"ERROR: {e}"


def load_skill(name: str) -> str:
    """Загрузить полную инструкцию скилла по имени (список скилов — в системном промпте)."""
    s = SKILLS.get(name)
    if not s:
        avail = ", ".join(SKILLS) or "(нет скилов)"
        return f"ERROR: скилл '{name}' не найден. Доступны: {avail}"
    try:
        with open(s["path"], encoding="utf-8") as f:
            return f.read()
    except Exception as e:
        return f"ERROR: {e}"


TOOL_FNS = {"bash": bash, "read_file": read_file, "write_file": write_file,
            "load_skill": load_skill}


def _tool(name: str, desc: str, props: dict, required: list) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required}}}


TOOLS = [
    _tool("bash", "Run a shell command and return its stdout/stderr.",
          {"command": {"type": "string"}}, ["command"]),
    _tool("read_file", "Read a text file, return its contents.",
          {"path": {"type": "string"}}, ["path"]),
    _tool("write_file", "Create or overwrite a text file.",
          {"path": {"type": "string"}, "content": {"type": "string"}},
          ["path", "content"]),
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
                                 "error": {"code": -32601, "message": "unsupported in mini-agent"}})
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
            "clientInfo": {"name": "mini-agent", "version": "1.0"}})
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
            "clientInfo": {"name": "mini-agent", "version": "1.0"}})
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
def llm(messages):
    """Постримеровать ответ. Текст печатается live; возвращается полный
    message dict (thinking в контекст не возвращается). Сбои сети/сервера:
    3 попытки с паузой, дальше — мягкая остановка."""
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
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").removeprefix("data:").strip()
                    if not line or line == "[DONE]":
                        continue
                    choices = json.loads(line).get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    if chunk := delta.get("reasoning_content"):
                        if CFG["show_thinking"]:
                            if not in_think:
                                print(GRAY + "⋯ ", end="", flush=True)
                                in_think = True
                            print(chunk, end="", flush=True)
                    if chunk := delta.get("content"):
                        if in_think:
                            print(RESET, end="", flush=True)
                            in_think = False
                        parts.append(chunk)
                        print(chunk, end="", flush=True)
                    for tc in delta.get("tool_calls") or []:
                        acc = calls.setdefault(tc.get("index", 0),
                                               {"id": "", "name": "", "args": ""})
                        acc["id"] = tc.get("id") or acc["id"]
                        fn = tc.get("function") or {}
                        acc["name"] += fn.get("name") or ""
                        acc["args"] += fn.get("arguments") or ""
            if in_think:
                print(RESET, end="", flush=True)
            print()
            msg = {"role": "assistant", "content": "".join(parts)}
            tcs = [{"id": c["id"] or f"call_{i}", "type": "function",
                    "function": {"name": c["name"], "arguments": c["args"]}}
                   for i, c in sorted(calls.items())]
            if tcs:
                msg["tool_calls"] = tcs
            return msg
        except Exception as e:
            last_err = e
            if attempt < 3:
                print(f"  (сбой: {e} — повтор {attempt + 1}/3)", flush=True)
                time.sleep(3)
    print(f"  ERROR: {last_err} — запрос отменён")
    return {"role": "assistant", "content": ""}


# ---------- агентский цикл ----------
def run(task: str, history: list) -> None:
    history.append({"role": "user", "content": task})
    for step in range(1, MAX_STEPS + 1):
        msg = llm(history)
        calls = msg.get("tool_calls")
        if not calls:
            return
        history.append(msg)
        for c in calls:
            name = c["function"]["name"]
            fn = TOOL_FNS.get(name)
            args = json.loads(c["function"].get("arguments") or "{}")
            print(f"  шаг {step}: {name}({json.dumps(args, ensure_ascii=False)[:120]})")
            result = fn(**args) if fn else f"ERROR: неизвестный инструмент {name}"
            print(f"  -> {str(result)[:300]}")
            history.append({"role": "tool", "tool_call_id": c["id"],
                             "content": str(result)})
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
                task = input("задача> ")
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if task in ("/quit", "/exit"):
                break
            if task.strip():
                run(task, history)
