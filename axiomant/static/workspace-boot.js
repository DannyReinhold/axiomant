/* Apply browser-local workspace preferences before first paint. Kept external
 * because the web asset response uses a restrictive Content-Security-Policy. */
(() => {
  try {
    document.documentElement.dataset.theme = localStorage.getItem('axiomant.ui.theme') || 'obsidian';
    document.documentElement.dataset.layout = localStorage.getItem('axiomant.ui.layout') || 'docked';
  } catch {
    document.documentElement.dataset.theme = 'obsidian';
    document.documentElement.dataset.layout = 'docked';
  }
})();
