# -*- coding: utf-8 -*-
"""Проверка данных программы: python check.py"""

from curriculum import WEEKS, learn_url

assert set(WEEKS) == set(range(1, 27)), "должны быть темы 1-26"
for topic, wk in WEEKS.items():
    for key in ("theme", "task", "task_result", "learn", "read", "words"):
        assert key in wk, f"тема {topic}: нет ключа {key}"
    url = learn_url(wk)
    assert url.startswith("https://www.youtube.com/results?search_query="), f"тема {topic}: битая обучалка"
    for pair in wk["words"]:
        assert len(pair) == 2, f"тема {topic}: слово {pair} без толкования"

print("OK: 26 тем, у каждой обучалка, книга и слова")
