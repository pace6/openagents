import { ApiError } from '@/lib/api';
import type { TranslateFn } from '@/lib/i18n';

/** What a change to a file, a folder or a trash entry is. */
export type FileTarget = 'file' | 'folder' | 'trash';

/**
 * The words for a Files change the server turned down.
 *
 * The server refuses (403) a change to anything the person may not change —
 * for a folder or a trash entry, one file in it is enough, and then nothing
 * changes — and answers 404 for what they cannot see, as if it were not
 * there. Anything else keeps the server's own message, or `fallback`.
 */
export function fileErrorMessage(err: unknown, t: TranslateFn, target: FileTarget, fallback: string): string {
  if (err instanceof ApiError) {
    if (err.status === 403) {
      return target === 'folder'
        ? t('folders.noPermission')
        : target === 'trash'
          ? t('trash.noPermission')
          : t('files.noPermission');
    }
    if (err.status === 404) return t('files.notFound');
    if (err.serverMessage) return err.serverMessage;
  }
  return fallback;
}
