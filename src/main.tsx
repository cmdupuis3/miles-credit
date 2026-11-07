// Entry point. Fonts are bundled (self-hosted): the studio's CSP and sandbox allow nothing from other origins.

import '@fontsource-variable/archivo/wdth.css';
import '@fontsource/ibm-plex-sans/latin-400.css';
import '@fontsource/ibm-plex-sans/latin-500.css';
import '@fontsource/ibm-plex-sans/latin-600.css';
import '@fontsource/ibm-plex-mono/latin-400.css';
import '@fontsource/ibm-plex-mono/latin-500.css';
import './styles/sketch.css';
import './styles/gui.css';

import { render } from 'preact';
import { App } from './app';
import { startRouter } from './lib/router';
import { startBridge } from './state/bridge';
import { startGuide } from './state/guide';
import { startStore } from './state/store';

startRouter();
startStore();
startBridge();
startGuide();
render(<App />, document.getElementById('app')!);
