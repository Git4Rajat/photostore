import React from 'react';
import { createRoot } from 'react-dom/client';
import '@fontsource-variable/jost';
import '@fontsource-variable/figtree';
import './index.css';
import './mockups/mockups.css';
import './mockups/prototype/prototype.css';
import PrototypeApp from './mockups/prototype/PrototypeApp';
import WakingNotice from './components/shared/WakingNotice';
import { checkBackendAtBoot } from './services/backendWaking';
import { resolveApiUrl } from './services/apiClient';

const rootElement = document.getElementById('root');
if (rootElement) {
  // If the API is asleep at page load, say so right away rather than waiting
  // for the first request to turn slow.
  checkBackendAtBoot(resolveApiUrl('health').replace(/\/health$/, ''), Date.now() - performance.now());
  const root = createRoot(rootElement);
  root.render(
    <React.StrictMode>
      <PrototypeApp />
      <WakingNotice />
    </React.StrictMode>
  );
}