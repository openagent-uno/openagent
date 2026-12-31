// A handle is supplied by the file picker for one operation. It is never persisted.
export interface SelectedFile {
  name: string;
  getFile(): Promise<{ size: number; arrayBuffer(): Promise<ArrayBuffer> }>;
  createWritable(options: { mode: 'exclusive' }): Promise<{
    write(data: string): Promise<void>; close(): Promise<void>; abort(): Promise<void>;
  }>;
}

export async function restoreWorkFile(
  selected: SelectedFile, expected: {name: string; text: string}, replacement: string,
  current: () => boolean, consent: () => Promise<boolean>,
) {
  async function check() {
    if (!current() || selected.name !== expected.name) throw new Error('Selection changed');
    const file = await selected.getFile();
    if (file.size > 32768 || new TextDecoder('utf-8', { fatal: true, ignoreBOM: true })
      .decode(await file.arrayBuffer()) !== expected.text || !current()) throw new Error('Contents changed');
  }
  await check();
  if (!await consent()) return false;
  await check();
  const stream = await selected.createWritable({ mode: 'exclusive' });
  try {
    await check();
    await stream.write(replacement);
    await check();
    await stream.close();
    return true;
  } catch (error) {
    await stream.abort().catch(() => undefined);
    throw error;
  }
}
