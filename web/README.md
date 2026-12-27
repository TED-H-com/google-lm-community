# google-lm web

A Vite/React application with shared AFFiNE theme variables, a typed TanStack
router, TanStack Query for server state, Radix controls, and English / Taiwan
Traditional Chinese catalogs. Read `DESIGN.md` before changing the interface.

## Run and build

```sh
pnpm --dir web install --frozen-lockfile
pnpm --dir web gen:api
# Run glm serve in a separate terminal, using the assigned GLM_PORT.
pnpm --dir web dev
make web
GLM_AUTH_DISABLED=1 uv --directory server run glm serve
make check
make e2e
```

`pnpm dev` listens on `127.0.0.1:$GLM_PORT+1` and proxies `/api` to
`127.0.0.1:$GLM_PORT`. If GLM_PORT is absent the development fallback is 18340
for Python and 18341 for Vite; configure GLM_PORT for the Python process too.
The production build uses same-origin `/api/v1`. `make web` also copies it to
`server/src/glm/web_dist`, the package's default static directory.
`GLM_WEB_DIST=/absolute/path/to/web/dist` overrides that directory. Run `make web`
before building a Python wheel to include the assets. Without assets, the server
shows build instructions. Browser tests pick an ephemeral port and stop Vite.

Development now uses the merged real API by default. Mocks are opt-in and excluded from production:

- `VITE_MOCK_API=features`: mock sources, notes, models,
  search, and chat; notebook registry, session, storage, tokens, and jobs are real.
- `VITE_MOCK_API=all pnpm --dir web dev`: a complete in-memory demo. Any nonempty
  token signs in except `invalid`. Reload resets demo content and sign-in.
- `VITE_MOCK_API=off pnpm --dir web dev` (default): all calls use the actual API.

Use `[fail]` in a mock question for a failure after partial text. A mock URL
containing `fail` fails ingestion; file uploads over 10 MiB return 413. Duplicate
URLs/text return the existing source. Upload progress distinguishes bytes sent
from the server/database saving phase. Source and job lists poll as a group.

## Browser authentication

The browser posts a token once, then uses an HttpOnly signed cookie; tokens never
enter a URL, localStorage, or sessionStorage. All writes send `X-GLM-Request: 1`.
A notebook access-token sign-in opens its notebook directly. Revoking that token
invalidates its cookie on the next API call. An explicit bearer header takes
precedence over a cookie.

Cookies default to Secure and expire in 12 hours. Use HTTPS in production.
For **local HTTP development only**, set `GLM_SESSION_SECURE=0` on the API process.
`GLM_SESSION_SECRET` may specify a signing key; otherwise the owner token derives
it. Without either, an ephemeral process key makes sessions expire on restart;
configure a shared secret for multiple processes in that case. Owner-token
rotation invalidates owner and notebook cookies. `GLM_SESSION_SECONDS` controls
the lifetime (60–604800). Logout clears this browser's cookie; stateless logout
cannot invalidate a previously copied cookie globally.

## Add a feature without changing a shared registry

A feature owns one directory. Discovery uses `import.meta.glob`; no handwritten
central feature or handler list exists. For example, create:

```text
src/features/inbox/
  feature.tsx
  Inbox.tsx
  api.ts
  mock.ts
  locales/en.json
  locales/zh-Hant.json
```

```tsx
// feature.tsx
import type { Feature } from '../../app/features';
import { Inbox } from './Inbox';
export default {
  id: 'inbox',
  routes: [{ path: '/n/$nb/inbox', component: Inbox }],
  navigation: [{ path: '/n/$nb/inbox', label: 'inbox.title', notebook: true, order: 40 }],
} satisfies Feature;
```

`Inbox` receives `{ nb: string }`. Use literal `path` values. `pnpm gen:routes`
extracts those values with the TypeScript parser and generates the typed route
constructors and `FeaturePath` union. Dev, build, tests, and typecheck regenerate
it automatically. This generated file is ignored: each checkout derives it from
its own features, avoiding merge conflicts while retaining typed links/params.
The runtime components and descriptors still come from the glob registry.

Navigation entries accept optional `order` (default 100); conversation is 0, activity 20,
settings 30. Existing features without an order continue to work. The phone app menu
uses the same entries as desktop navigation.

Feature descriptors may also provide:

- `settings`: `{ id, component }` notebook settings sections.
- `rightPanels`: `{ id, label, component }`; components receive `nb` and
  `openSource(id, citation?)`. Multiple panels automatically get a tab strip.
- `sourceViewers`: `{ id, matches(source), component }` extensions rendered under
  extracted text; components receive `nb` and `source`.
- `messageRenderers`: `{ format, component }`; components receive `message` and
  `onCitation`. Unknown formats fall back to safe Markdown.
- `sourceCaches`: query-key roots (`[root, nb, ...]`) of lists the feature builds from
  the notebook's sources, for example a list of notes. `useRefreshSources` refreshes
  them together with the sources, so a change made by another feature (an answer saved
  as a note, an upload, a deletion) shows up without a reload.

Translation catalogs are flat key/value JSON dictionaries with namespaced keys.
Both languages must contain exactly the same keys. `useI18n().t(key, variables)`
uses `{name}` interpolation. Tests reject missing literal keys, untranslated JSX
prose, duplicate catalog keys, and several Simplified Chinese UI terms. Browser
preferences store only language/theme. Content and app credentials remain on the
server. Browser/system language defaults to Traditional Chinese for `zh-*`.

Per-feature API modules use `api/client.ts` for fetch, errors, same-origin
credentials, custom headers, pagination, and multipart upload. HTTP types
are generated from the complete local FastAPI OpenAPI (`pnpm gen:api`, no running
server needed). `api/types.ts` retains its exported names as thin aliases, plus
manual types for SSE and the API's loose planning/timing objects. Request aliases
make server-defaulted fields optional. The same command writes mock request
schemas to `mocks/schema.generated.json`. Validators mirror the server, including
its current `extra="ignore"` behavior: unknown fields are discarded, not stored.
If the API changes to `extra="forbid"`, regenerate to reject them instead.

A `mock.ts` exports `scope = 'feature'` and `handlers` (MSW handlers). The glob
loader finds it automatically. Foundation-only handlers use `scope = 'foundation'`.
Keep runtime mock state in memory; never use a second persistence backend.

## Verification

`pnpm check`: ESLint, strict TypeScript, Vitest, production build.
`make e2e`: Chromium workflows plus screenshots of each screen in light/dark at
1440×900 and 390×844, a 768px layout check, and both workspace languages.
`GLM_SHOTS_DIR` overrides the screenshot output directory.

The same API client contract runs against the mock by default. At integration:

```sh
GLM_E2E_BASE_URL=http://127.0.0.1:PORT \
GLM_E2E_NOTEBOOK=disposable-notebook \
pnpm --dir web test tests/contracts.test.ts
```

Use an auth-disabled local integration server, a running ingestion worker, and a
configured deterministic chat model. It creates/purges only its own sources,
creates/deletes its own thread, and creates/revokes its own token. It does not
initialize databases or modify another token/source. The optional notebook slug
defaults to the first ready notebook. The real contract is explicitly skipped
when `GLM_E2E_BASE_URL` is absent. `make e2e-live` supplies it automatically.

A separate production smoke command uses the supplied GLM_TEST_ADMIN_* settings
and GLM_PORT, creates a random GLMT_ Oracle schema, starts the real `glm serve`,
uses Chromium to inspect notebooks/storage/jobs and write settings, reads that
write directly from Oracle, then stops the server and drops its schema:

```sh
make web
uv --directory server run python ../web/scripts/live-smoke.py
```

Citation tests cover prose versus code/links, unavailable/out-of-range markers,
Unicode code-point offsets (including emoji and 𠮷), and bounded range requests.
The viewer renders one 8,000-code-point window at a time, enlarged when necessary
to contain a citation (API maximum 200,000); previous/next replace the window.
It pins cited versions. Notes load complete text for editing, expose live preview
and historical versions, and respect `metadata.managed_by`.

## Real-server browser gate

```sh
make e2e-live
# Optional: retain screenshots in a chosen output directory
GLM_SHOTS_DIR=/absolute/path/to/shots make e2e-live
```

Start a disposable local Oracle test database and export `GLM_TEST_ADMIN_PASSWORD`
into the shell before running the gate. `GLM_TEST_ADMIN_USER` defaults to `SYSTEM`;
`GLM_TEST_ADMIN_DSN` defaults to `127.0.0.1:${GLM_ORACLE_PORT:-15210}/FREEPDB1`.
The launcher does not load `~/.config/google-lm/dev.env`. If `GLM_TEST_ADMIN_PASSWORD`
is unset, it falls back to an exported `GLM_ORACLE_PASSWORD` or `ORACLE_PWD`.

The gate builds the production application, creates uniquely named test schemas,
starts real `glm serve` and `glm worker` on a loopback port, and runs the client
contract and live Playwright tests. Cleanup stops the processes it started and
attempts to drop the test schemas it created. It does not start or stop Docker.

Only fake model profiles and a fake embedder are configured; Markdown, PDF and
binary fixtures are generated locally. The browser rejects external requests.
No provider credentials, cloud accounts, model downloads or external services
are needed once the toolchain, Python/npm dependencies, and Playwright Chromium
are cached. A missing `web/node_modules` is restored with an offline
frozen-lockfile install; Python also runs with `UV_OFFLINE=1`. Provision package
and browser caches once before running in a fully disconnected environment.

API and worker logs remain in `.agent/e2e-live-*.log`. Playwright keeps traces
for failed tests. When the failure handler finds Playwright output, it copies it to
`.agent/live-failures/` before the private temporary directory is removed.
The harness uses an empty, run-local OCI configuration.
Default screenshots go to `.agent/live-shots/`. The script waits up to 15 seconds
for readiness, bounds child commands, and returns nonzero on failed assertions.
Contract and browser failures are collected so one does not hide the other.

The live suite requires a stopped answer to keep its partial text and allows a
subsequent question. It also requires a reload during generation to recover to
a finished or stopped answer with text. These are required assertions, not
expected failures.

Notebook model defaults use the real server's `settings.models.chat` and `.fast`.
The old browser-only `chat_model`/`fast_model` keys are no longer written. The
selector shows profile label, model and the notebook-default annotation; completed
messages retain their actual profile/model caption. Unknown SSE events are ignored;
`thread.updated` continues to be read after `message.completed`. `progress` supports
`planning|searching|writing` and `elapsed_ms`. Without it, elapsed-time status stays
neutral until text actually arrives. Stored streaming messages poll every second.

Reading links preserve thread/source/version/code-point range/page in the URL
fragment, with no token or source text. Reload fetches the same version/range.
The viewer waits for the version's character count and clamps explicit ranges;
full note reads omit `end` and use the response's `end`/`total_chars` to continue.
Markdown source line styling preserves the exact stored text, including fences,
table delimiters, whitespace, emoji and astral Han characters.

Only the normal variable Inter and Source Code Pro font files are bundled from the
unmodified theme package. CJK uses the system stack; KaTeX retains its math fonts.
