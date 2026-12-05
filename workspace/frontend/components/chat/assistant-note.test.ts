// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { AssistantChips } from './assistant-note';

vi.mock('@/lib/i18n', async () => {
  const { getCatalogue } = await import('@/lib/i18n/messages');
  const { translate } = await import('@/lib/i18n/translate');
  return { useT: () => (key: string) => translate(getCatalogue('th-TH'), {}, 'th-TH', key) };
});

it('updates a pending chip to missed at the deadline and shows a new attempt as pending', () => {
  vi.useFakeTimers();
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.setSystemTime(1000);
  const host = document.createElement('div');
  const root = createRoot(host);
  try {
    act(() => root.render(createElement(AssistantChips, { value: {
      golf: { display_name: 'Golf', delivered: false, pending_until: 2000 },
    } })));
    expect(host.textContent).toContain('กำลังส่ง');
    act(() => { vi.advanceTimersByTime(999); });
    expect(host.textContent).toContain('กำลังส่ง');
    act(() => { vi.advanceTimersByTime(1); });
    expect(host.textContent).toContain('ไม่ถึง');
    act(() => root.render(createElement(AssistantChips, { value: {
      golf: { display_name: 'Golf', delivered: false, pending_until: 3000 },
    } })));
    expect(host.textContent).toContain('กำลังส่ง');
    act(() => root.render(createElement(AssistantChips, { value: {
      golf: { display_name: 'Golf', delivered: false, pending_until: 3000, missed: true },
    } })));
    expect(host.textContent).toContain('ไม่ถึง');
  } finally {
    act(() => root.unmount());
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});
