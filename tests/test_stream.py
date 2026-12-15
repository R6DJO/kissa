#!/usr/bin/env python3
"""Проверка SSE-парсера без сети: python3 tests/test_stream.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kissa as ma


def sse(*payloads) -> list:
    """JSON-пейлоады → фейковый SSE-поток (bytes с префиксом data:)."""
    return [f"data: {p}\n".encode() for p in payloads] + [b"data: [DONE]\n"]


def test_iter_delta_chunks() -> None:
    stream = sse(
        '{"choices":[{"delta":{"reasoning_content":"думаю"}}]}',
        '{"choices":[{"delta":{"content":"прив"}}]}',
        '{"choices":[{"delta":{"content":"ет"}}]}',
        '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
              '"function":{"name":"bash","arguments":"ls"}}]}}]}',
        '{"choices":[]}',               # чанк без choices — пропускается
        '{"choices":[{"delta":{}}]}',   # пустой delta
        '',                             # пустая data-строка — пропускается
    )
    stream += [b": keep-alive\n", b"\n"]  # SSE-комментарий и пустая строка
    deltas = list(ma.iter_delta_chunks(stream))
    assert [d.get("content") for d in deltas if "content" in d] == ["прив", "ет"]
    assert deltas[0]["reasoning_content"] == "думаю"
    assert deltas[3]["tool_calls"][0]["function"]["name"] == "bash"


def test_accumulate_tool_call() -> None:
    calls = {}
    # фрагменты приходят разбитыми: name/arguments в разных чанках,
    # index 1 раньше index 0 — сборка должна восстановить порядок
    ma.accumulate_tool_call(calls, {"index": 1, "id": "c2",
                                     "function": {"name": "bash", "arguments": "{\n"}})
    ma.accumulate_tool_call(calls, {"index": 0, "id": "c1",
                                     "function": {"name": "edi"}})
    ma.accumulate_tool_call(calls, {"index": 0,
                                     "function": {"name": "t_file",
                                                  "arguments": "{\"path\":\"a\"}"}})
    msg = ma.finish_message(["привет"], calls)
    assert msg["content"] == "привет"
    assert msg["tool_calls"] == [
        {"id": "c1", "type": "function",
         "function": {"name": "edit_file", "arguments": "{\"path\":\"a\"}"}},
        {"id": "c2", "type": "function",
         "function": {"name": "bash", "arguments": "{\n"}}]


def test_finish_message() -> None:
    calls = {}
    ma.accumulate_tool_call(calls, {"index": 0,
                                     "function": {"name": "x", "arguments": "1"}})
    assert ma.finish_message([], calls)["tool_calls"][0]["id"] == "call_0"
    assert "tool_calls" not in ma.finish_message(["hi"], {})


def test_execute_call_bad_args() -> None:
    """Битый tool_call не роняет цикл — становится ERROR: в истории."""
    def call(args: str, name: str = "bash") -> str:
        return ma._execute_call({"id": "c1",
                                 "function": {"name": name, "arguments": args}})
    assert call("ls").startswith("ERROR")                      # не-JSON
    assert call("[1, 2]").startswith("ERROR")                  # не-объект
    assert call('{"command": "echo hi", "nope": 2}').startswith("ERROR")  # лишнее поле
    assert call("", name="unknown_tool").startswith("ERROR")   # нет такого инструмента


def test_think_tag_filter() -> None:
    """Фильтр <think>-тегов: теги, разорванные границей чанков, не текут."""
    f = ma.ThinkTagFilter()
    assert f.feed("a<thi") == ("a", "")          # хвост '<thi' удержан
    assert f.feed("nk>дум") == ("", "дум")       # тег добран → рассуждение
    assert f.feed("аю</th") == ("", "аю")
    assert f.feed("ink>b") == ("b", "")          # закрыли → обычный текст
    assert f.flush() == ("", "")

    # незакрытый <think>: рассуждение уходит из feed, буфер пуст
    f = ma.ThinkTagFilter()
    assert f.feed("x<think>abc") == ("x", "abc")
    assert f.feed("ещё") == ("", "ещё")
    assert f.flush() == ("", "")

    # '<thin' так и не стал тегом — обычный текст
    f = ma.ThinkTagFilter()
    assert f.feed("code thin<k") == ("code thin<k", "")
    assert f.flush() == ("", "")

    # хвост '<' удержан, но тегом не стал — в flush выходит как текст
    f = ma.ThinkTagFilter()
    assert f.feed("x<") == ("x", "")
    assert f.flush() == ("<", "")

    # несколько тегов подряд: plain и reasoning не смешиваются
    f = ma.ThinkTagFilter()
    plain = reasoning = ""
    for chunk in ("go <think>ra", "in</think>tail"):
        p, r = f.feed(chunk)
        plain, reasoning = plain + p, reasoning + r
    assert (plain, reasoning) == ("go tail", "rain")


def main() -> int:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
    print("все тесты прошли")
    return 0


if __name__ == "__main__":
    sys.exit(main())
