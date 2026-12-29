export interface IframeBuildMetaRecord {
  entry: string;
  buildId: string;
  previousBuildId: string | null;
  changed: boolean;
  hostMismatch: boolean;
}

const knownIframeBuildIds = new Map<string, string>();

export function getHostBuildId(): string {
  const env = (import.meta as { env?: Record<string, unknown> }).env;
  const raw = env?.VITE_ASTRBOT_BUILD_ID;
  return typeof raw === "string" ? raw.trim() : "";
}

function extractBuildNamespace(buildId: string): string | null {
  const dashIdx = buildId.indexOf("-");
  if (dashIdx <= 0) return null;
  return buildId.slice(0, dashIdx).toLowerCase();
}

export function recordIframeBuildMeta(
  entry: string,
  buildId: string,
  expectedHostBuildId = getHostBuildId(),
): IframeBuildMetaRecord {
  const normalizedEntry = entry.trim() || "default";
  const normalizedBuildId = buildId.trim();
  const normalizedExpected = expectedHostBuildId.trim();
  const previousBuildId = knownIframeBuildIds.get(normalizedEntry) ?? null;
  const changed =
    previousBuildId !== null &&
    normalizedBuildId.length > 0 &&
    previousBuildId !== normalizedBuildId;
  if (normalizedBuildId.length > 0) {
    knownIframeBuildIds.set(normalizedEntry, normalizedBuildId);
  }
  const buildNs = extractBuildNamespace(normalizedBuildId);
  const expectedNs = extractBuildNamespace(normalizedExpected);
  const sameNamespace =
    !buildNs || !expectedNs || buildNs === expectedNs;
  const hostMismatch =
    sameNamespace &&
    normalizedExpected.length > 0 &&
    normalizedBuildId.length > 0 &&
    normalizedBuildId !== normalizedExpected;

  return {
    entry: normalizedEntry,
    buildId: normalizedBuildId,
    previousBuildId,
    changed,
    hostMismatch,
  };
}

export function resetIframeBuildMetaRegistry(): void {
  knownIframeBuildIds.clear();
}
