# Деплой плагина gates на флот. Дизайн: docs/2026-08-23-plugin-deploy-design.md
#
# Pre-deploy гейт (чистое дерево + тесты) живёт В САМОМ скрипте, а не здесь: цель `deploy` —
# удобная обёртка, а не точка контроля. Когда гейт стоял в Makefile, документированный прямой
# вызов `python3 -B scripts/deploy_gates.py` мутировал флот вообще без проверок.
PYTHON ?= python3
override PYTHONDONTWRITEBYTECODE := 1
export PYTHONDONTWRITEBYTECODE

# Значение остаётся буквальным: иначе make вычислил бы `$(shell …)` в HOST ещё до проверки имени.
override HOST := $(value HOST)
export HOST

.PHONY: test check clean-pycache deploy gates-restore deploy-status recertify accept-kimi

test:
	$(PYTHON) -B -m pytest tests/ -q

check:                       ## то же, что проверит деплой: чистое дерево + тесты
	@$(PYTHON) -B -c "import sys; sys.path.insert(0,'plugins/gates/scripts'); \
	 import codex_review_gate as g; sys.exit(0 if g.working_tree_clean() else 1)" \
	 || { echo "✗ дерево грязное — выкатывать нечего воспроизводимого"; exit 1; }
	@$(MAKE) --no-print-directory test

# Путь берёт шелл, а не make: подстановка make попадает в текст команды и исполнилась бы.
clean-pycache:               ## явно удалить regenerable cache только в деревьях Gates
	@set -eu; cd -P .; here=$$PWD; \
	check_root() { \
		root=$$1; \
		case "$$root" in /*) ;; *) echo "✗ root не абсолютный: $$root" >&2; exit 1 ;; esac; \
		[ -d "$$root" ] || return 0; \
		path=/; old_ifs=$$IFS; IFS=/; set -f; \
		for part in $$root; do \
			[ -n "$$part" ] || continue; \
			path=$${path%/}/$$part; \
			if [ -L "$$path" ]; then \
				echo "✗ symlink в root очистки: $$path" >&2; exit 1; \
			fi; \
		done; \
		IFS=$$old_ifs; set +f; \
	}; \
	for root in "$$here/plugins/gates" \
		"$$HOME/.claude/plugins/cache/lenar-gates/gates" \
		"$$HOME/.kimi-code/plugins/managed/gates"; do \
		check_root "$$root"; \
	done; \
	for root in "$$here/plugins/gates" \
		"$$HOME/.claude/plugins/cache/lenar-gates/gates" \
		"$$HOME/.kimi-code/plugins/managed/gates"; do \
		if [ -d "$$root" ]; then \
			find "$$root" -type d -name __pycache__ -prune -exec rm -rf -- {} +; \
		fi; \
	done

deploy:                      ## опубликовать origin/main и обновить весь флот из GitHub
	$(PYTHON) -B scripts/deploy_gates.py

gates-restore:               ## вернуть хост на прошлую версию: make gates-restore HOST=…
	@test -n "$$HOST" || { echo "usage: make gates-restore HOST=<id>"; exit 1; }
	$(PYTHON) -B scripts/deploy_gates.py --restore "$$HOST"

deploy-status:               ## что сейчас на флоте
	@$(PYTHON) -B scripts/deploy_gates.py --status

# Без параметров НАМЕРЕННО: make раскрывает `$(…)` в значениях переменных до любой валидации.
# Явная цель — только argv скрипта: $(PYTHON) -B scripts/recertify.py --model claude-…
# (`make recertify MODEL=…` скрипт отвергает, а не молча игнорирует.)
recertify:                   ## перекалибровать Claude-ревьюера на модель, куда указывает алиас
	$(PYTHON) -B scripts/recertify.py

accept-kimi:                 ## одноразовая live-приёмка reviewed artifact через Kimi Server API
	$(PYTHON) -B scripts/kimi_acceptance.py
