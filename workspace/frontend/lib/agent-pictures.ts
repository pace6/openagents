import { createContext, useContext } from 'react';

/** Each bot's own picture by agent name ("beam:<seed>" or an https URL),
 *  provided by the workspace so AgentAvatar draws it wherever a bot appears.
 *  Empty outside a workspace (shared pages): every bot draws its default. */
export const AgentPicturesContext = createContext<Record<string, string | null | undefined>>({});

export function useAgentPicture(name: string): string | null | undefined {
  return useContext(AgentPicturesContext)[name];
}
