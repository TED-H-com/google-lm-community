import {
  useEffect,
  useState,
  type ComponentType,
  type ComponentProps,
} from "react";
import { Loading } from "./ui";

function Pending() {
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setVisible(true), 150);
    return () => clearTimeout(timer);
  }, []);
  return visible ? <Loading /> : null;
}

/** Keep feature metadata eager; fetch its screen only when it is actually rendered. */
// Match React.lazy's component inference, including components with different required props.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function lazyView<ViewType extends ComponentType<any>>(
  load: () => Promise<{ default: ViewType }>,
  preload = false,
) {
  type View = ComponentType<ComponentProps<ViewType>>;
  let loaded: View | undefined;
  let pending: Promise<View> | undefined;
  const start = () =>
    (pending ??= load().then((module) => {
      loaded = module.default;
      return loaded;
    }));
  // Handle preload rejection here; a mounted screen reports it through its ErrorBoundary.
  if (preload) void start().catch(() => {});
  return function LazyView(props: ComponentProps<ViewType>) {
    const [Component, setComponent] = useState<View | undefined>(() => loaded);
    const [failure, setFailure] = useState<{ error: unknown }>();
    useEffect(() => {
      if (Component) return;
      let active = true;
      let timer: ReturnType<typeof setTimeout>;
      const started = performance.now();
      void start().then(
        (component) => {
          const elapsed = performance.now() - started;
          // DESIGN.md: show skeletons after 150ms, then keep them for at least 300ms.
          const delay = elapsed >= 150 ? Math.max(0, 450 - elapsed) : 0;
          if (!active) return;
          if (delay)
            timer = setTimeout(() => setComponent(() => component), delay);
          else setComponent(() => component);
        },
        (error) => {
          if (active) setFailure({ error });
        },
      );
      return () => {
        active = false;
        clearTimeout(timer);
      };
    }, [Component]);
    if (failure) throw failure.error;
    return Component ? <Component {...props} /> : <Pending />;
  };
}
