# jet_architecture

Инструменты для построения модели C4 любой компании в LikeC4: скиллы, агенты, хуки, проверки. Модель конкретной компании (источники, `.c4`, файл решений, иконки, кэши, ревью) лежит в `projects/<имя>/` и в git не попадает (`.gitignore`); у каждого проекта свой `likec4.config.json`. Команды — из корня репозитория; скрипты находят проект сами, если он один, иначе `C4_PROJECT=projects/<имя>`. Как работать с моделью — скилл `likec4-project`; синтаксис `.c4` — `likec4-dsl`.

## Карта оркестрации

| Скилл | Кого запускает | Кто что может писать (держит хук `c4_guard.py`) |
|---|---|---|
| `arch-review` | агента `c4-architect`, он по очереди выполняет `arch-check-access`, `arch-check-coupling`, `arch-check-data-flow`, `arch-check-data-ownership`, `arch-check-integration`, `arch-check-model-hygiene`, `arch-check-sprawl` | `reviewer`: файлы только в `projects/<имя>/reviews/`, Bash — подготовка фактов в `projects/<имя>/.cache/arch-review/` |
| `c4-from-sources` | этап 1 — `c4-verifier` и `c4-researcher`; этапы 2–3 — `c4-fixer`; этап 4 — `c4-auditor` | `readonly` у verifier, researcher, auditor; `fixer` — только `projects/<имя>/generated/`, один файл — один fixer |
| `likec4-project`, `likec4-dsl` | никого | — |

Агентов запускает главная сессия. У агентов `c4-*` нет инструмента `Agent`, поэтому вложенных запусков нет.

Хуки проекта (`.claude/settings.json`):
- `PostToolUse` (Edit/Write) → `c4_after_edit.py`: после правки модели запускает быструю проверку и возвращает ошибки агенту. Правку не блокирует.
- `Stop` → `c4_stop.py`: не даёт главной сессии закончить, пока `verify.py` находит ошибки. Блокирует один раз подряд. Агенты при завершении вызывают `SubagentStop`, а не `Stop`, поэтому их работу этот хук не проверяет: её проверяют этапы с `c4-verifier` и `c4-auditor`.

## Правила для скиллов, агентов и хуков

1. Что обязательно, держит хук, а не текст. Агент с Edit, Write или Bash обязан иметь `PreToolUse`-guard (правило `ORCH-GUARD`). Почему: фразу «модель не правит» модель может нарушить, а хук с кодом 2 — нет.
2. Guard при сбое блокирует. Если guard падает с кодом 1, Claude Code считает это неблокирующей ошибкой и пропускает вызов.
3. Значения frontmatter с `: ` берутся в кавычки. Почему: невалидный YAML загружается без полей, и скилл остаётся без `description`.
4. Новый скилл или агент вписывается в таблицу выше. Агент называет запускающий его скилл в `description`, а скилл называет агента в тексте (`ORCH-LINK`).
5. Изменил правило guard — добавь случай в `tools/claude-config/test_hooks.py`.
6. `SKILL.md` не длиннее 500 строк. Справочный материал выносится в отдельные файлы.

## Проверки перед push

`lefthook` (`lefthook.yml`) перед `git push` запускает:

| Проверка | Что ловит |
|---|---|
| `tools/claude-config/lint.py` | правила официальной документации skills, sub-agents, hooks и правила `ORCH-*` этого проекта (список — `tools/claude-config/RULES.md`) |
| `tools/claude-config/test_hooks.py` | guard действительно разрешает и блокирует то, что задумано; хуки соблюдают контракт (коды выхода, JSON) |
| `skillsaw` (`.skillsaw.yaml`) | frontmatter, ссылки, бюджет контекста, опасные хуки; старый долг — в `.skillsaw-baseline.json` |
| `tools/claude-config/skill-validator.sh` | структура скиллов, токены, ссылки |
| `tools/claude-config/janitor.sh` | skills-janitor: prompt injection, скрытые инструкции, `curl \| sh` |

Вручную: `npx lefthook run pre-push`. Нужны `uv` и `go`.
