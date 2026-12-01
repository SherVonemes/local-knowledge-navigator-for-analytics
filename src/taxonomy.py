"""Generic term rules: evidence of mentions, never claims of semantic coverage."""
import re

TOPICS = {
    'design': ('Эксперименты', 'Дизайн экспериментов', r'a\s*[/–-]\s*b|а\s*[/–-]\s*б|randomi[sz](?:ed|ation)|рандомизац\w*|switchback|эксперимент\w*'),
    'metrics': ('Эксперименты', 'Метрики и ratio', r'ratio(?:[ -]metric\w*)?|метрик\w*|metrics?'),
    'cuped': ('Эксперименты', 'CUPED и снижение дисперсии', r'cuped|cure|variance reduction|снижени\w* дисперси\w*'),
    'mde': ('Эксперименты', 'MDE и мощность', r'mde|minimum detectable effect|statistical power|статистическ\w* мощност\w*'),
    'interference': ('Эксперименты', 'Взаимное влияние участников', r'interference|spillovers?|sutrva|sutva|интерференци\w*|взаимное влияние участников'),
    'analysis': ('Аналитика', 'Методы анализа', r'analytics|аналитик\w*|regression|регресси\w*|causal inference|причинн\w* вывод\w*'),
    'gap': ('Аналитика', 'GAP analysis', r'gap[ -]analysis|gap[ -]анализ\w*|анализ разрывов'),
    'product': ('Продукт и бизнес', 'Продукт и бигтех', r'big\s?tech|бигтех\w*|product management|продуктов\w*|marketplace\w*|маркетплейс\w*'),
    'network-effects': ('Продукт и бизнес', 'Сетевые эффекты бизнеса', r'network effects?|сетев\w* эффект\w*'),
}
RULES = {key: re.compile(r'(?<!\w)(?:' + value[2] + r')(?!\w)', re.IGNORECASE) for key, value in TOPICS.items()}


def classify(sections):
    evidence = {}
    for section in sections:
        for key, pattern in RULES.items():
            if key in evidence:
                continue
            match = pattern.search(section['text'])
            if match:
                evidence[key] = {'term': match.group(), 'section_id': section['section_id'], 'locator': section['locator']}
        if len(evidence) == len(TOPICS):
            break
    return evidence


def topic_path(key):
    group, title, _ = TOPICS[key]
    return f'Темы/{group}/{title}.md'
