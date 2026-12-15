#!/usr/bin/env python3
"""Проверка файловых инструментов без LLM: python3 tests/test_tools.py"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kissa as ma


def test_read(tmp_path) -> None:
    tmp = str(tmp_path)
    p = os.path.join(tmp, "big.txt")
    with open(p, "w") as f:
        for i in range(1, 5001):
            f.write(f"line {i}\n")
    r = ma.read_file(p)
    assert "line 1" in r and "line 2000" in r and "line 2001" not in r, r[:200]
    assert "offset=2001" in r  # пометка об усечении
    r = ma.read_file(p, offset=2001, limit=2)
    assert r.startswith("line 2001\nline 2002\n") and "offset=2003" in r, r
    assert ma.read_file(os.path.join(tmp, "nope.txt")).startswith("ERROR")


def test_edit(tmp_path) -> None:
    tmp = str(tmp_path)
    p = os.path.join(tmp, "a.py")
    with open(p, "w") as f:
        f.write("def foo():\n    return 1\n\ndef bar():\n    return 2\n")
    assert "применено" in ma.edit_file(p, "return 1", "return 42")
    assert "return 42" in open(p).read()
    # неоднозначность → ошибка, файл не тронут
    r = ma.edit_file(p, "return", "X")
    assert r.startswith("ERROR") and "2 раз" in r, r
    assert "return 42" in open(p).read()
    # не найдена → ошибка
    assert ma.edit_file(p, "def baz():", "x").startswith("ERROR")
    # несколько правок: атомарность — при сбое одна правка файл не меняет
    before = open(p).read()
    r = ma.edit_file(p, edits=[{"old_text": "def foo():", "new_text": "def foo2():"},
                               {"old_text": "def nonexist():", "new_text": "x"}])
    assert r.startswith("ERROR") and open(p).read() == before, r
    # все правки нашлись → применились разом
    r = ma.edit_file(p, edits=[{"old_text": "def foo():", "new_text": "def foo2():"},
                               {"old_text": "return 2", "new_text": "return 3"}])
    assert "применено 2" in r, r
    c = open(p).read()
    assert "def foo2" in c and "return 3" in c
    # replace_all
    p2 = os.path.join(tmp, "b.py")
    with open(p2, "w") as f:
        f.write("x\nx\nx\n")
    assert "3" in ma.edit_file(p2, "x", "y", replace_all=True)
    assert open(p2).read() == "y\ny\ny\n"
    # пустая old_text
    assert ma.edit_file(p2, "", "z").startswith("ERROR")


def test_search(tmp_path) -> None:
    tmp = str(tmp_path)
    os.makedirs(os.path.join(tmp, "pkg"))
    for name, text in (("a.py", "def foo():\n    x = 1\n"),
                       ("b.txt", "foo here\n"),
                       ("pkg/c.py", "foo2()\n")):
        with open(os.path.join(tmp, name), "w") as f:
            f.write(text)
    r = ma.search("foo", tmp)
    assert "a.py:1: def foo" in r and "b.txt:1" in r and "c.py:1" in r, r
    r = ma.search("foo", tmp, glob="*.py")
    assert "b.txt" not in r and "a.py:1" in r, r
    assert ma.search("[", tmp).startswith("ERROR")  # кривой regex
    assert "(совпадений нет)" in ma.search("zzz", tmp)
    assert ma.search("foo", os.path.join(tmp, "nope")).startswith("ERROR")


def test_write(tmp_path) -> None:
    tmp = str(tmp_path)
    p = os.path.join(tmp, "w.txt")
    assert "записал" in ma.write_file(p, "hello")
    assert open(p).read() == "hello"


def main() -> int:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            with tempfile.TemporaryDirectory() as tmp:
                fn(tmp)
            print(f"ok {name}")
    print("все тесты прошли")
    return 0


if __name__ == "__main__":
    sys.exit(main())
