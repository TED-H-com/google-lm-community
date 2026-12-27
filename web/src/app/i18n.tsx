import {
  createContext,
  useContext,
  useEffect,
  useState,
  type ReactNode,
} from "react";
export type Language = "en" | "zh-Hant";
type Catalog = Record<string, string>;
export const catalogs: Record<Language, Catalog> = { en: {}, "zh-Hant": {} };
const modules = import.meta.glob<{ default: Catalog }>(
  "../features/*/locales/*.json",
  { eager: true },
);
for (const [path, module] of Object.entries(modules)) {
  const language = path.includes("/zh-Hant.json") ? "zh-Hant" : "en";
  for (const [key, value] of Object.entries(module.default)) {
    if (key in catalogs[language])
      throw new Error(`Duplicate translation: ${key}`);
    catalogs[language][key] = value;
  }
}
function preference() {
  const stored = localStorage.getItem("glm.language");
  return stored === "en" || stored === "zh-Hant"
    ? stored
    : navigator.language.startsWith("zh")
      ? "zh-Hant"
      : "en";
}
/** Plural selection belongs to the shared catalog layer, not individual views. */
export function translate(language: Language, key: string, vars: Record<string, string | number> = {}) {
  const plural = typeof vars.count === "number"
    ? catalogs[language][`${key}_${new Intl.PluralRules(language).select(vars.count)}`]
    : undefined;
  return (plural ?? catalogs[language][key] ?? key).replace(/\{(\w+)\}/g, (_, name) =>
    String(vars[name] ?? `{${name}}`),
  );
}
const Context = createContext<{
  language: Language;
  setLanguage: (l: Language) => void;
  t: (key: string, vars?: Record<string, string | number>) => string;
}>({
  language: "en",
  setLanguage: () => {},
  t: (key, vars = {}) => {
    const lang = preference();
    return translate(lang, key, vars);
  },
});
export function I18nProvider({ children }: { children: ReactNode }) {
  const [language, setLanguage] = useState<Language>(preference);
  useEffect(() => {
    document.documentElement.lang = language;
    localStorage.setItem("glm.language", language);
  }, [language]);
  const t = (key: string, vars: Record<string, string | number> = {}) =>
    translate(language, key, vars);
  return (
    <Context.Provider value={{ language, setLanguage, t }}>
      {children}
    </Context.Provider>
  );
}
export const useI18n = () => useContext(Context);
