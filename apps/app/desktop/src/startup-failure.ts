/** What a person reads when the application cannot open.
 *
 * The code is a system error code or an error class, never the original text:
 * that can contain local paths, and belongs in the console output only.
 */
export function startupFailureMessage(error: unknown): { title: string; message: string } {
  const raw = (error as { code?: unknown } | null)?.code;
  const name = error instanceof Error ? error.name : '';
  const code = typeof raw === 'string' && /^[A-Z][A-Z0-9_]{1,63}$/.test(raw) ? raw
    : /^[A-Za-z]{1,40}$/.test(name) ? name : 'Unknown';
  return {
    title: 'OpenAgent could not open',
    message: 'Try again. If it still happens, reinstall the app: your settings and accounts stay in place.'
      + `\n\nCode: ${code}`,
  };
}
