# -*- coding: utf-8 -*-
"""Проверка данных программы: python check.py"""

from curriculum import CHALLENGES, DAILY_SPEECH, MONOLOGUE_QUESTIONS, WEEKS

assert set(WEEKS) == set(range(1, 27)), "должны быть темы 1-26"
for topic, wk in WEEKS.items():
    for key in ("theme", "task", "task_result", "speech", "read", "words"):
        assert key in wk, f"тема {topic}: нет ключа {key}"
    for pair in wk["words"]:
        assert len(pair) == 2, f"тема {topic}: слово {pair} без толкования"
assert len(MONOLOGUE_QUESTIONS) == 30, "должно быть 30 вопросов"
assert set(DAILY_SPEECH) == set(range(7)), "упражнения на все 7 дней"
assert set(CHALLENGES) == set(range(1, 7)), "испытания на 6 блоков"

print("OK: 26 тем, 30 вопросов, 7 упражнений на день, 6 испытаний")
