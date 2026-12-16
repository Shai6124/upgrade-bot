# -*- coding: utf-8 -*-
"""Проверка данных программы: python check.py"""

from curriculum import CHALLENGES, DAILY_SPEECH, MONOLOGUE_QUESTIONS, WEEKS

assert set(WEEKS) == set(range(0, 27)), "должны быть недели 0-26"
for week, wk in WEEKS.items():
    for key in ("dates", "theme", "code", "code_result", "speech", "read", "words"):
        assert key in wk, f"неделя {week}: нет ключа {key}"
    assert isinstance(wk["words"], list), f"неделя {week}: words не список"
    for pair in wk["words"]:
        assert len(pair) == 2, f"неделя {week}: слово {pair} без перевода"
assert len(MONOLOGUE_QUESTIONS) == 30, "должно быть 30 вопросов"
assert set(DAILY_SPEECH) == set(range(7)), "упражнения на все 7 дней"
assert set(CHALLENGES) == set(range(1, 7)), "испытания на 6 месяцев"

print("OK: 27 недель, 30 вопросов, 7 упражнений на день, 6 испытаний")
