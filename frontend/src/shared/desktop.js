// The macOS app sets this flag before the page's scripts run. There, the page
// comes from the backend itself and repositories outlive the window.
export const isDesktop = () => globalThis.__CODEGRAPH_DESKTOP__ === true;
