import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { describe, expect, it } from "vitest";

const require = createRequire(import.meta.url);
const themeCSS = readFileSync(
  require.resolve("@toeverything/theme/style.css"),
  "utf8",
);
const tokensCSS = readFileSync("src/styles/tokens.css", "utf8");
export function contrast(a: string, b: string) {
  const luminance = (hex: string) => {
    const channels = hex
      .slice(1)
      .match(/../g)!
      .map((c) => parseInt(c, 16) / 255)
      .map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
    return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722;
  };
  const values = [luminance(a), luminance(b)].sort((x, y) => x - y);
  return (values[1] + 0.05) / (values[0] + 0.05);
}
function palette(theme: string) {
  const vars: Record<string, string> = {};
  for (const css of [themeCSS, tokensCSS]) {
    for (const [, selector, body] of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
      if (
        !selector.includes(":root") &&
        !selector.includes(`data-theme="${theme}"`) &&
        !selector.includes(`data-theme=${theme}`)
      )
        continue;
      for (const [, name, value] of body.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g))
        vars[name] = value.trim();
    }
  }
  const resolve = (name: string): string => {
    const value = vars[name];
    if (!value) throw new Error(`Undefined token: ${name}`);
    return value.startsWith("var(") ? resolve(value.slice(4, -1)) : value;
  };
  return resolve;
}

describe.each(["light", "dark"])("DESIGN §2 contrast in %s", (theme) => {
  const color = palette(theme);
  for (const surface of [
    "--glm-bg",
    "--glm-bg-panel",
    "--glm-bg-overlay",
    "--glm-bg-code",
  ])
    for (const ink of [
      "--glm-text",
      "--glm-text-2",
      "--glm-primary",
      "--glm-link",
      "--glm-danger-text",
    ])
      it(`${ink} on ${surface} is readable small text`, () => {
        expect(contrast(color(ink), color(surface))).toBeGreaterThanOrEqual(
          4.5,
        );
      });
  for (const fill of ["--glm-primary-fill", "--glm-danger"])
    it(`white label on ${fill} is readable`, () => {
      expect(
        contrast(color("--glm-on-primary"), color(fill)),
      ).toBeGreaterThanOrEqual(4.5);
    });
  for (const surface of ["--glm-bg", "--glm-bg-panel"])
    it(`control boundary on ${surface} remains visible`, () => {
      expect(
        contrast(color("--glm-control-border"), color(surface)),
      ).toBeGreaterThanOrEqual(3);
    });
  if (theme === "light")
    for (const ink of ["--glm-text-2", "--glm-primary", "--glm-danger-text"])
      it(`${ink} also meets the audit's #e9e9e9 reference surface`, () => {
        expect(contrast(color(ink), "#e9e9e9")).toBeGreaterThanOrEqual(4.5);
      });
});
