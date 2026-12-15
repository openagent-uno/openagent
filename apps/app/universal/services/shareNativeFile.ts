// Web and desktop use the browser's download flow in api.ts.
export async function shareNativeFile(_url: string, _name: string, _check: () => void): Promise<boolean> {
  return false;
}
