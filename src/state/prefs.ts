// The person's display preferences, kept in this browser (localStorage). Nothing here reaches the studio.

import { effect, signal } from '@preact/signals';

const KEY = 'credit-studio.showCommands';

function read(): boolean {
  try {
    return localStorage.getItem(KEY) === '1';
  } catch {
    return false;
  }
}

/** Show the CLI equivalent beside every action and panel. Off by default: each action still shows its command in its
 * own dialog or plan (DESIGN §2.1). */
export const showCommands = signal(typeof localStorage === 'undefined' ? false : read());

effect(() => {
  try {
    localStorage.setItem(KEY, showCommands.value ? '1' : '0');
  } catch {
    // Private mode or storage off: the toggle still works for this page.
  }
});
