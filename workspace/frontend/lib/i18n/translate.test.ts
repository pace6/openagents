import { expect, it } from 'vitest';
import { matchLocale } from './locales';
import { FALLBACK_CATALOGUE, getCatalogue } from './messages';
import { translate } from './translate';
it('resolves both nested and flat dotted catalog entries',()=>{
  const messages={'approvals.kinds.agentAccess':'Agent access',artifactPanel:{title:'Artifacts'}};
  expect(translate(messages,{},'en-US','approvals.kinds.agentAccess')).toBe('Agent access');
  expect(translate(messages,{},'en-US','artifactPanel.title')).toBe('Artifacts');
});

it('shows Send to assistant in Thai or English and uses English for untranslated Thai keys', () => {
  expect(matchLocale('th')).toBe('th-TH');
  expect(translate(getCatalogue('th-TH'), FALLBACK_CATALOGUE, 'th-TH', 'assistantNote.title')).toBe('ส่งให้ผู้ช่วย');
  expect(translate(getCatalogue('en-US'), FALLBACK_CATALOGUE, 'en-US', 'assistantNote.title')).toBe('Send to assistant');
  expect(translate(getCatalogue('th-TH'), FALLBACK_CATALOGUE, 'th-TH', 'slackSignals.promptEnable')).toBe('Enable');
});
