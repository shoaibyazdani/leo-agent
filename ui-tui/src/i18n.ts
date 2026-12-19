/**
 * Catalog lookup for the Ink frontend (T8).
 *
 * The Python side owns the prose and ships the current language's merged
 * catalog over the gateway protocol. This module only formats placeholders;
 * it never invents a string or a colour of its own.
 */

export interface I18nCatalog {
  language: string;
  fallback: string;
  languages: string[];
  strings: Record<string, string>;
}

export type Translate = (
  key: string,
  values?: Record<string, unknown>,
) => string;

/**
 * Replace `{name}` placeholders that are present in `values`.
 *
 * A missing value leaves the placeholder intact rather than printing
 * "undefined": a catalog mistake should stay visible, not corrupt a sentence.
 */
export function formatTemplate(
  template: string,
  values?: Record<string, unknown>,
): string {
  if (!values) return template;
  return template.replace(
    /\{([a-zA-Z_][a-zA-Z0-9_]*)\}/g,
    (match, name: string) =>
      Object.prototype.hasOwnProperty.call(values, name)
        ? String(values[name])
        : match,
  );
}

/** A translator bound to one catalog; unknown keys return the key itself. */
export function makeTranslator(catalog?: I18nCatalog): Translate {
  const strings = catalog?.strings || {};
  return (key, values) => formatTemplate(strings[key] ?? key, values);
}
