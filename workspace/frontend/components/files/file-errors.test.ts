import { expect, it } from 'vitest';
import { ApiError } from '@/lib/api';
import type { TranslateFn } from '@/lib/i18n';
import { fileErrorMessage } from './file-errors';

const t = ((key: string) => `<${key}>`) as TranslateFn;

it('says a refused change in words for what was changed, never as raw JSON', () => {
  const refused = new ApiError(403, '{"code":403,"message":"You cannot change 1 of the files in this folder"}');
  expect(fileErrorMessage(refused, t, 'folder', 'fallback')).toBe('<folders.noPermission>');
  expect(fileErrorMessage(refused, t, 'trash', 'fallback')).toBe('<trash.noPermission>');
  expect(fileErrorMessage(refused, t, 'file', 'fallback')).toBe('<files.noPermission>');
});

it('says what cannot be seen is not there', () => {
  expect(fileErrorMessage(new ApiError(404, '{"message":"Folder \\"x\\" not found"}'), t, 'folder', 'fallback'))
    .toBe('<files.notFound>');
});

it("keeps the server's message for anything else, else the fallback", () => {
  expect(fileErrorMessage(new ApiError(400, '{"message":"Cannot move a folder into itself"}'), t, 'folder', 'fallback'))
    .toBe('Cannot move a folder into itself');
  expect(fileErrorMessage(new ApiError(500, 'oops'), t, 'folder', 'fallback')).toBe('fallback');
  expect(fileErrorMessage(new Error('network'), t, 'file', 'fallback')).toBe('fallback');
});
