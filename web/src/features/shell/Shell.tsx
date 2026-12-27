import {
  Activity,
  isValidElement,
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { Link, Outlet, useParams } from "@tanstack/react-router";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  BookPanelIcon,
  ArrowLeftSmallIcon,
  MoreHorizontalIcon,
} from "@blocksuite/icons/rc";
import { useI18n, type Language } from "../../app/i18n";
import { useTheme, type Theme } from "../../app/theme";
import * as Menu from "@radix-ui/react-dropdown-menu";
import { notebookAPI } from "../notebooks/api";
import { navigation } from "../../app/features";
import { APIError, setUnauthorizedHandler } from "../../api/client";
import { sessionAPI } from "./api";
import { Empty, Loading, ErrorState, IconButton, errorText } from "../../components/ui";
export function Preferences({
  nb,
  signOut,
}: { nb?: string; signOut?: () => void } = {}) {
  const { language, setLanguage, t } = useI18n();
  const { theme, setTheme } = useTheme();
  return (
    <Menu.Root>
      <Menu.Trigger asChild>
        <button
          className="icon-button"
          aria-label={t("app.menu")}
          title={t("app.menu")}
        >
          <MoreHorizontalIcon />
        </button>
      </Menu.Trigger>
      <Menu.Portal>
        <Menu.Content className="menu app-menu" align="end" sideOffset={4}>
          {nb && (
            <>
              <div className="mobile-menu-navigation">
                {navigation
                  .filter((n) => n.notebook)
                  .map((n) => (
                    <Menu.Item asChild key={n.path}>
                      <Link to={n.path.replace("$nb", nb)}>{t(n.label)}</Link>
                    </Menu.Item>
                  ))}
              </div>
              <Menu.Separator className="mobile-menu-navigation menu-separator" />
            </>
          )}
          <Menu.Label className="menu-label">{t("app.language")}</Menu.Label>
          <Menu.RadioGroup
            value={language}
            onValueChange={(value) => setLanguage(value as Language)}
          >
            {[
              ["en", "app.english"],
              ["zh-Hant", "app.chinese"],
            ].map(([value, label]) => (
              <Menu.RadioItem key={value} value={value}>
                <span className="menu-indicator">
                  <Menu.ItemIndicator>✓</Menu.ItemIndicator>
                </span>
                {t(label)}
              </Menu.RadioItem>
            ))}
          </Menu.RadioGroup>
          <Menu.Separator className="menu-separator" />
          <Menu.Label className="menu-label">{t("app.theme")}</Menu.Label>
          <Menu.RadioGroup
            value={theme}
            onValueChange={(value) => setTheme(value as Theme)}
          >
            {["system", "light", "dark"].map((value) => (
              <Menu.RadioItem key={value} value={value}>
                <span className="menu-indicator">
                  <Menu.ItemIndicator>✓</Menu.ItemIndicator>
                </span>
                {t(`app.${value}`)}
              </Menu.RadioItem>
            ))}
          </Menu.RadioGroup>
          {signOut && (
            <>
              <Menu.Separator className="menu-separator" />
              <Menu.Item onSelect={signOut}>{t("app.signOut")}</Menu.Item>
            </>
          )}
        </Menu.Content>
      </Menu.Portal>
    </Menu.Root>
  );
}
export function Shell({
  nb: nbProp,
  children,
  startupTimeoutMs = 5000,
}: {
  nb?: string;
  children?: ReactNode;
  startupTimeoutMs?: number;
} = {}) {
  const { t } = useI18n();
  const params = useParams({ strict: false }) as { nb?: string };
  const nb = nbProp ?? params?.nb;
  const client = useQueryClient();
  const [startupTimedOut, setStartupTimedOut] = useState(false);
  const [pathname, setPathname] = useState(() =>
    typeof window !== "undefined" ? window.location.pathname : "",
  );
  useEffect(() => {
    const sync = () => setPathname(window.location.pathname);
    sync();
    window.addEventListener("popstate", sync);
    const origPush = history.pushState;
    const origReplace = history.replaceState;
    history.pushState = function (...args) {
      const ret = origPush.apply(this, args);
      sync();
      return ret;
    };
    history.replaceState = function (...args) {
      const ret = origReplace.apply(this, args);
      sync();
      return ret;
    };
    return () => {
      window.removeEventListener("popstate", sync);
      history.pushState = origPush;
      history.replaceState = origReplace;
    };
  }, []);
  const session = useQuery({
    queryKey: ["session"],
    queryFn: sessionAPI.get,
    retry: false,
  });
  useEffect(() => {
    if (!session.isPending || session.error) {
      setStartupTimedOut(false);
      return;
    }
    const timer = setTimeout(() => {
      setStartupTimedOut(true);
    }, startupTimeoutMs);
    return () => clearTimeout(timer);
  }, [session.isPending, session.error, startupTimeoutMs]);
  const wrongTokenNotebook =
    !!nb &&
    !!session.data?.authenticated &&
    !!session.data.notebook &&
    session.data.notebook !== nb;
  const notebook = useQuery({
    queryKey: ["notebook", nb],
    queryFn: () => notebookAPI.get(nb!),
    enabled: !!nb && !!session.data?.authenticated && !wrongTokenNotebook,
    retry: false,
  });
  const [reauthRequired, setReauthRequired] = useState(false);
  const expired = useRef(false);
  const [sessionCheckError, setSessionCheckError] = useState<unknown>();
  const sessionCheckFlight = useRef<Promise<boolean> | null>(null);
  const verifySession = useCallback(() => {
    const current = client.getQueryData<{ authenticated?: boolean }>([
      "session",
    ]);
    if (!current?.authenticated || expired.current) return Promise.resolve(false);
    if (sessionCheckFlight.current) return sessionCheckFlight.current;
    setSessionCheckError(undefined);
    const p = sessionAPI
      .get()
      .then((latest) => {
        if (!latest.authenticated) {
          expired.current = true;
          setReauthRequired(true);
        }
        return latest.authenticated;
      })
      .catch((err) => {
        setSessionCheckError(err);
        return false;
      })
      .finally(() => {
        sessionCheckFlight.current = null;
      });
    sessionCheckFlight.current = p;
    return p;
  }, [client]);
  useEffect(() => {
    // A page the browser restores from its back/forward cache still shows what it showed
    // when it was left. Ask the server whether that session still exists.
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) void verifySession();
    };
    addEventListener("pageshow", restored);
    return () => removeEventListener("pageshow", restored);
  }, [verifySession]);
  useEffect(() => setUnauthorizedHandler(verifySession), [verifySession]);
  if (startupTimedOut && session.isPending)
    return (
      <div className="page">
        <Empty title={t("error.startTitle")} detail={t("error.startDetail")}>
          <button
            className="primary"
            onClick={() => {
              setStartupTimedOut(false);
              void client.resetQueries({ queryKey: ["session"] });
            }}
          >
            {t("common.retry")}
          </button>
        </Empty>
      </div>
    );
  if (session.isPending) return <Loading />;
  const sessionFailure = session.error || sessionCheckError;
  const connectionError = <div className="page"><ErrorState error={t("auth.serverUnreachable")} retry={() => {
    setSessionCheckError(undefined);
    if (session.error) void session.refetch(); else void verifySession();
  }} /></div>;
  if (!session.data?.authenticated) {
    if (sessionFailure) return connectionError;
    return <SignIn />;
  }
  const suspended = reauthRequired || !!sessionFailure;
  const inaccessibleNotebook = !suspended && (
    wrongTokenNotebook ||
    (!!nb && !notebook.data &&
      notebook.error instanceof APIError &&
      [401, 403, 404].includes(notebook.error.status)));
  const isOwnerSession = Boolean(
    session.data.auth_disabled || !session.data.notebook,
  );
  const currentPath =
    typeof window !== "undefined" ? window.location.pathname : pathname;
  const isSettingsRoute =
    Boolean(
      nb &&
        currentPath.replace(/\/+$/, "") ===
          `/n/${encodeURIComponent(nb)}/settings`,
    ) ||
    (isValidElement(children) &&
      (children.type as { name?: string })?.name === "Settings");
  const showNotebookNav =
    !!nb &&
    !inaccessibleNotebook &&
    (!!notebook.data ||
      ((!notebook.isPending || notebook.isFetched) && isOwnerSession));
  const homeHref = session.data.notebook ? `/n/${session.data.notebook}` : "/";
  return (
    <>
      {reauthRequired ? <SignIn onAuthenticated={() => { expired.current = false; setReauthRequired(false); setSessionCheckError(undefined); }} /> : sessionFailure ? connectionError : null}
      <Activity mode={suspended ? "hidden" : "visible"}>
      <header
        className={`app-header${showNotebookNav ? " notebook-header" : ""}`}
      >
        <Link to="/" className="brand">
          <BookPanelIcon />
          <span>{t("app.name")}</span>
        </Link>
        {showNotebookNav && (
          <div className="mobile-notebook-heading">
            <Link
              to="/"
              className="icon-button"
              aria-label={t("app.notebooks")}
            >
              <ArrowLeftSmallIcon />
            </Link>
            <h1 className="truncate">{notebook.data?.title ?? nb}</h1>
          </div>
        )}
        {showNotebookNav && (
          <nav aria-label={t("app.notebooks")}>
            <Link to="/" className="back-link">
              <ArrowLeftSmallIcon />
              <span>{t("app.notebooks")}</span>
            </Link>
            {navigation
              .filter((item) => item.notebook)
              .map((item) => (
                <Link
                  key={item.path}
                  to={item.path.replace("$nb", nb)}
                  activeProps={{ className: "active" }}
                  activeOptions={{ exact: true }}
                >
                  {t(item.label)}
                </Link>
              ))}
          </nav>
        )}
        <div className="header-end">
          <Preferences
            nb={showNotebookNav ? nb : undefined}
            signOut={
              session.data.auth_disabled
                ? undefined
                : () => {
                    // Load the application afresh once the session has ended: nothing of
                    // the notebook stays on the screen or in memory, and what is shown
                    // next is what the server says (the sign-in form, or — if ending the
                    // session failed — the application, still signed in).
                    const leave = () => {
                      client.clear();
                      location.replace("/");
                    };
                    void sessionAPI.signOut().then(leave, leave);
                  }
            }
          />
        </div>
      </header>
      <main className="app-main">
        {inaccessibleNotebook ? (
          <div className="page">
            <Empty
              title={t("auth.notebookInaccessibleTitle")}
              detail={t("auth.notebookInaccessibleDetail")}
            >
              <a className="button primary" href={homeHref}>
                {t(
                  session.data.notebook
                    ? "auth.returnToNotebook"
                    : "auth.returnToNotebooks",
                )}
              </a>
            </Empty>
          </div>
        ) : nb && notebook.isPending && !notebook.isFetched ? (
          <Loading />
        ) : nb &&
          notebook.error &&
          !notebook.data &&
          !(isSettingsRoute && isOwnerSession) ? (
          <div className="page">
            <ErrorState
              error={errorText(notebook.error, t)}
              retry={() => void notebook.refetch()}
            />
          </div>
        ) : (
          children ?? <Outlet />
        )}
      </main>
      </Activity>
    </>
  );
}
export function SignIn({ onAuthenticated }: { onAuthenticated?: () => void } = {}) {
  const { t } = useI18n();
  const client = useQueryClient();
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  return (
    <div className="signin-page">
      <header className="app-header">
        <span className="brand">
          <BookPanelIcon />
          {t("app.name")}
        </span>
        <Preferences />
      </header>
      <div className="signin-content">
        <div className="signin-mark">
          <BookPanelIcon />
        </div>
        <h1>{t("auth.title")}</h1>
        <p className="muted">{t("auth.detail")}</p>
        <form
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            setError(undefined);
            try {
              const session = await sessionAPI.signIn(token);
              setToken("");
              const previous = client.getQueryData<{ notebook?: string | null }>(["session"]);
              if (session.notebook && previous?.notebook !== session.notebook) {
                client.removeQueries({ predicate: q => q.queryKey[0] !== "session" && q.queryKey[1] !== session.notebook });
              }
              // Keep mounted form state and cached notebook data during reauthentication.
              // Re-fetch server state without turning every panel back into a loading screen.
              void client.invalidateQueries({ predicate: q => q.queryKey[0] !== "session" });
              client.setQueryData(["session"], session);
              onAuthenticated?.();
              const prefix = session.notebook
                ? `/n/${encodeURIComponent(session.notebook)}`
                : null;
              if (
                prefix &&
                location.pathname !== prefix &&
                !location.pathname.startsWith(`${prefix}/`)
              ) {
                history.pushState(null, "", prefix);
                dispatchEvent(new PopStateEvent("popstate"));
              }
            } catch (err) {
              setError(err);
            } finally {
              setBusy(false);
            }
          }}
        >
          <label>
            {t("auth.token")}
            <input
              type="password"
              name="token"
              autoComplete="current-password"
              value={token}
              onChange={(e) => setToken(e.target.value)}
              required
              autoFocus
            />
          </label>
          {error != null && <ErrorState error={errorText(error, t)} />}
          <button className="primary sign-in" disabled={busy || !token}>
            {busy ? t("common.working") : t("auth.signIn")}
          </button>
        </form>
        <p className="caption muted">{t("auth.private")}</p>
      </div>
    </div>
  );
}
export function Back({ onClick }: { onClick: () => void }) {
  const { t } = useI18n();
  return (
    <IconButton label={t("common.back")} onClick={onClick}>
      <ArrowLeftSmallIcon />
    </IconButton>
  );
}
