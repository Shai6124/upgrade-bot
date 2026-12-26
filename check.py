# -*- coding: utf-8 -*-
"""Проверка данных программы: python check.py"""

from curriculum import WEEKS, learn_url, stepik_url

assert set(WEEKS) == set(range(1, 27)), "должны быть темы 1-26"
for topic, wk in WEEKS.items():
    for key in ("theme", "task", "task_result", "learn", "read", "words"):
        assert key in wk, f"тема {topic}: нет ключа {key}"
    for builder in (learn_url, stepik_url):
        url = builder(wk)
        assert url.startswith("https://"), f"тема {topic}: битая ссылка {url}"
    for pair in wk["words"]:
        assert len(pair) == 2, f"тема {topic}: слово {pair} без толкования"

print("OK: 26 тем, у каждой видео, курсы с тестами, книга и слова")
