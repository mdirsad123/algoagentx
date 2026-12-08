export const getApiBaseUrl = (): string => {
  const configured = (process.env.NEXT_PUBLIC_API_URL || process.env.NEXT_PUBLIC_API_SERVER || '').replace(/\/+$/, '');
  if (configured) {
    // Development only: a phone on the same Wi-Fi opens the dev site via the PC's LAN address
    // (e.g. an email verification link). "localhost" there is the phone itself, so call the API
    // on the same host instead. Production builds never take this branch.
    if (process.env.NODE_ENV !== 'production' && typeof window !== 'undefined') {
      try {
        const target = new URL(configured);
        const { hostname } = window.location;
        const loopback = (h: string) => h === 'localhost' || h === '127.0.0.1';
        if (loopback(target.hostname) && !loopback(hostname)) {
          target.hostname = hostname;
          return target.toString().replace(/\/+$/, '');
        }
      } catch {
        /* keep the configured value */
      }
    }
    return configured;
  }

  if (typeof window !== 'undefined') {
    const { hostname, origin } = window.location;
    if (hostname === 'localhost' || hostname === '127.0.0.1') return 'http://localhost:8000';
    // Production is served behind Nginx, which proxies /api/* to FastAPI:8000.
    // Use the browser origin so Oracle/public deployments do not expose :8000.
    return origin;
  }

  return 'http://localhost:8000';
};

export const getBackendCallbackUrl = (path: string): string => {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  return `${getApiBaseUrl()}${normalizedPath}`;
};
