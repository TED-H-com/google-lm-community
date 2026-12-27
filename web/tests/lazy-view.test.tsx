import { act, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { lazyView } from "../src/components/lazyView";
import { I18nProvider } from "../src/app/i18n";

afterEach(() => vi.useRealTimers());

it("delays the loading state and keeps it visible for 300ms", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] });
  let resolve!: (value: { default: () => React.JSX.Element }) => void;
  const pending = new Promise<{ default: () => React.JSX.Element }>(done => { resolve = done; });
  const load = vi.fn(() => pending);
  const View = lazyView(load);
  const view = render(
    <I18nProvider>
      <View />
    </I18nProvider>,
  );
  await act(() => vi.advanceTimersByTimeAsync(149));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(screen.getByRole("status")).toHaveTextContent("Loading");
  await act(async () => {
    resolve({ default: () => <p>Ready</p> });
  });
  await act(() => vi.advanceTimersByTimeAsync(299));
  expect(screen.queryByText("Ready")).not.toBeInTheDocument();
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(screen.getByText("Ready")).toBeInTheDocument();
  view.unmount();
  render(<View />);
  expect(screen.getByText("Ready")).toBeInTheDocument();
  expect(load).toHaveBeenCalledTimes(1);
});

it("renders a fast import without flashing a skeleton", async () => {
  const View = lazyView(async () => ({
    default: ({ name }: { name: string }) => <p>{name}</p>,
  }));
  render(<View name="Screen" />);
  expect(await screen.findByText("Screen")).toBeInTheDocument();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});
