import { Directory, File, Paths } from 'expo-file-system';
import { randomUUID } from 'expo-crypto';
import { isAvailableAsync, shareAsync } from 'expo-sharing';

export async function shareNativeFile(url: string, name: string, check: () => void): Promise<boolean> {
  if (!await isAvailableAsync()) throw new Error('Sharing is not available');
  check();
  const directory = new Directory(Paths.cache, 'share-' + randomUUID());
  directory.create();
  try {
    const file = await File.downloadFileAsync(url, new File(directory, name));
    check();
    await shareAsync(file.uri);
    return true;
  } finally {
    if (directory.exists) directory.delete();
  }
}
