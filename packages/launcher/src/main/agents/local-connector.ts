/**
 * The local connector is the daemon: it runs this device's agents and keeps the
 * device online in its workspaces. Switched off, the app is only a workspace
 * client — nothing runs here and the device shows as offline.
 *
 * Settings key holding the user's choice. Absent until the user (or the first
 * local agent) makes one.
 */
export const LOCAL_CONNECTOR_KEY = "localConnector"

/**
 * The error a start fails with while the connector is off. A code, not prose:
 * the renderer checks for it and offers to turn the connector on.
 */
export const LOCAL_CONNECTOR_OFF = "LOCAL_CONNECTOR_OFF"

/**
 * Whether the connector should run: only by an explicit choice. Upstream also
 * runs it when ~/.openagents already lists agents; here that folder may hold
 * agents from an earlier agn, and opening the app must not start them.
 */
export function localConnectorEnabled(
  stored: unknown,
  _localAgentCount: number,
): boolean {
  return stored === true
}
