// YAML parsing for the config editor, kept apart so js-yaml loads only with the editor (its own chunk).

import { dump, load } from 'js-yaml';

/** Parse a config (YAML 1.2 core schema, like the studio's ruamel). Empty text is an empty mapping. */
export function parseConfig(text: string): unknown {
  if (!text.trim()) return {};
  return load(text);
}

/** A section as YAML, for editing once the form has changed it (the file's comments live on in the file). */
export function dumpSection(key: string, value: unknown): string {
  return dump({ [key]: value }, { noRefs: true, lineWidth: 110 }).replace(/\n$/, '');
}
