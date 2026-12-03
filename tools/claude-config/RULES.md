# Правила `lint.py`

ERROR валит push, warning показывается (`--strict` валит и на нём).

| Правило | Уровень | Что | Источник |
|---|---|---|---|
| `SKILL-FILE` | error | папка скилла без `SKILL.md` | [skills] |
| `SKILL-FRONTMATTER` | error | frontmatter не с первой строки, не закрыт, невалидный YAML (тогда скилл грузится без полей) | [skills] |
| `SKILL-NAME` | error | `name` ≠ имя папки, запрещённые символы, зарезервированные имена (`synced`, `anthropic-skills*`) | [skills] |
| `SKILL-DESC` | error | нет `description`; `description` + `when_to_use` > 1536 символов (обрезается) | [skills] |
| `SKILL-SIZE` | error | `SKILL.md` > 500 строк | [skills] |
| `SKILL-FIELD` | error | неизвестное поле (молча игнорируется), неверные `effort`/`context`/`shell`/`agent`/`compatibility` | [skills] |
| `AGENT-FRONTMATTER` | error | то же для `.claude/agents/*.md` | [sub-agents] |
| `AGENT-NAME`, `AGENT-DESC` | error | нет `name`/`description`, `name` ≠ имя файла, `:` или `-` в начале | [sub-agents] |
| `AGENT-FIELD` | error | неизвестное поле, неверные `model`/`permissionMode`/`color`/`effort`/`memory`/`isolation` | [sub-agents] |
| `AGENT-TOOLS` | warning | неизвестный инструмент в `tools` | [sub-agents] |
| `AGENT-SKILLS` | error | `skills:` ссылается на несуществующий скилл или на скилл с `disable-model-invocation` | [sub-agents] |
| `AGENT-SAFETY` | warning | `permissionMode: bypassPermissions` | [sub-agents] |
| `HOOK-EVENT`, `HOOK-SHAPE` | error | неизвестное событие, неверная структура | [hooks] |
| `HOOK-HANDLER` | error | неизвестный `type`, лишние поля, нет обязательного, неверный `timeout` | [hooks] |
| `HOOK-MATCHER` | error / warning | невалидный regex; matcher у события без matcher'ов; неизвестный инструмент | [hooks] |
| `HOOK-SCRIPT` | error | скрипт хука не существует или не компилируется | [hooks] |
| `HOOK-PATH` | warning | путь к скрипту относительно cwd, а не `$CLAUDE_PROJECT_DIR` | [hooks] |
| `HOOK-ORPHAN` | warning | скрипт в `.claude/hooks/`, который ни один хук не запускает | проект |
| `SETTINGS-JSON` | error | `.claude/settings.json` или `settings.local.json` — невалидный JSON (Claude Code его не прочитает, хуки не сработают) | [hooks] |
| `ORCH-GUARD` | error | агент может Edit/Write/Bash без `PreToolUse`-guard | проект |
| `ORCH-LINK` | error | агент пишет «запускается скиллом X», а X агента не называет | проект |
| `ORCH-ORPHAN` | warning | агента не называет ни один скилл и ни `CLAUDE.md` | проект |
| `ORCH-MAP` | warning | нет `CLAUDE.md` или в его карте нет какого-то скилла или агента | проект |
| `REF-MISSING` | warning | скилл или агент ссылается на файл, которого нет | проект |

[skills]: https://code.claude.com/docs/en/skills
[sub-agents]: https://code.claude.com/docs/en/sub-agents
[hooks]: https://code.claude.com/docs/en/hooks
