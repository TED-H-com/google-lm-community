.PHONY: dev-db check test lint fmt types
UV = uv --directory server run

dev-db:
	./dev/oracle-up.sh
check: lint types test
lint:
	$(UV) ruff check .
	$(UV) ruff format --check .
fmt:
	$(UV) ruff format .
	$(UV) ruff check --fix .
types:
	$(UV) pyright
test:
	./dev/test.sh

.PHONY: web web-check e2e
web:
	pnpm --dir web build
	rm -rf server/src/glm/web_dist
	mkdir -p server/src/glm/web_dist
	cp -R web/dist/. server/src/glm/web_dist/
web-check:
	pnpm --dir web check
check: web-check
e2e:
	pnpm --dir web e2e

.PHONY: e2e-live
e2e-live:
	./dev/e2e-live.sh
	GLM_RESEARCH_BROWSER=1 ./dev/test.sh tests/test_research.py::test_research_browser

.PHONY: publisher-contract
publisher-contract:
	./dev/publisher-contract.sh "$(TB)"

.PHONY: page-renderer page-renderer-check
page-renderer:
	pnpm --dir web build:pages
page-renderer-check:
	node web/packages/page-renderer/build.mjs --check
check: page-renderer-check

.PHONY: measure
measure:
	./dev/test.sh -m "measure and not live" -s

# Standalone checks for the community tools. Only the local rclone backend is used.
.PHONY: tools-check
tools-check:
	cmp LICENSE server/LICENSE
	cmp THIRD_PARTY_NOTICES.md server/THIRD_PARTY_NOTICES.md
	@command -v rclone >/dev/null || { echo 'Install rclone to run tools-check.' >&2; exit 1; }
	$(UV) --locked ruff check --config pyproject.toml ../tools
	$(UV) --locked ruff format --check --config pyproject.toml ../tools
	$(UV) --locked pyright ../tools
	UV_LOCKED=1 GLM_TEST_ADMIN_DSNS= RCLONE_CONFIG=/dev/null ./dev/test.sh -c pyproject.toml ../tools/tests
