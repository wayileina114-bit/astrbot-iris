import { formatApiState } from './labels';

export type SettingsSaveOutcome =
  | 'saved'
  | 'available'
  | 'conflict'
  | 'save_failed'
  | 'saved_reload_failed'
  | 'timeout'
  | 'unknown';

export type PendingWriteOutcomeKind =
  | 'saved_reload_failed'
  | 'unknown'
  | 'timeout'
  | 'conflict';

export type PendingReconcileStatus =
  | 'field_missing'
  | 'value_diverged'
  | 'value_matched_reload_unconfirmed'
  | 'verified_match';

export interface ClassifiedSaveOutcome {
  outcome: SettingsSaveOutcome;
  toastTone: 'ok' | 'warn' | 'err';
  toastText: string;
  notice: string;
  lockSubmit: boolean;
  clearDraft: boolean;
}

export function classifySettingsSaveResponse(
  res: { state?: string; revision?: string | number } | null | undefined,
  targetLabel?: string,
): ClassifiedSaveOutcome {
  const prefix = targetLabel ? `「${targetLabel}」` : '';
  const state = typeof res?.state === 'string' ? res.state.trim() : '';

  if (state === 'saved') {
    return {
      outcome: 'saved',
      toastTone: 'ok',
      toastText: targetLabel ? `已更新「${targetLabel}」并重载插件` : '已提交的设置已保存并重载',
      notice: '',
      lockSubmit: false,
      clearDraft: true,
    };
  }

  if (state === 'available') {
    return {
      outcome: 'available',
      toastTone: 'ok',
      toastText: targetLabel ? `「${targetLabel}」配置未变化` : '配置未变化',
      notice: '',
      lockSubmit: false,
      clearDraft: true,
    };
  }

  if (state === 'conflict') {
    return {
      outcome: 'conflict',
      toastTone: 'warn',
      toastText: `${prefix}存在版本冲突，已保留未保存草稿`,
      notice: '配置版本已在其他位置更新，已保留当前草稿；请先重新读取最新配置后再决定是否提交',
      lockSubmit: false,
      clearDraft: false,
    };
  }

  if (state === 'saved_reload_failed') {
    return {
      outcome: 'saved_reload_failed',
      toastTone: 'warn',
      toastText: `${prefix}已保存，但插件重载失败，请刷新核对`,
      notice: '配置已写入磁盘，但插件热重载失败；已锁定重复提交，请勿重复提交，请刷新核对或重启后生效',
      lockSubmit: true,
      clearDraft: false,
    };
  }

  if (
    state === 'save_failed' ||
    state === 'invalid_value' ||
    state === 'invalid_request' ||
    state === 'unavailable' ||
    state === 'unauthenticated'
  ) {
    const label = formatApiState(state);
    return {
      outcome: 'save_failed',
      toastTone: 'err',
      toastText: `${prefix}保存失败（${label}），已保留当前草稿`,
      notice: `保存失败（${label}），已保留当前草稿，请检查后重试`,
      lockSubmit: false,
      clearDraft: false,
    };
  }

  return {
    outcome: 'unknown',
    toastTone: 'warn',
    toastText: `${prefix}保存结果待核对，已锁定重复提交，请刷新核对`,
    notice: '保存结果待核对（回执缺失或状态未知）；已锁定重复提交，请先刷新核对最新配置',
    lockSubmit: true,
    clearDraft: false,
  };
}

export function classifySettingsSaveError(
  err: unknown,
  targetLabel?: string,
): ClassifiedSaveOutcome {
  const prefix = targetLabel ? `「${targetLabel}」` : '';
  const raw = err as { code?: string; isTimeout?: boolean; status?: number; message?: string } | null;
  const isTimeout = Boolean(
    raw?.isTimeout ||
    raw?.code === 'timeout' ||
    raw?.status === 408 ||
    raw?.status === 504 ||
    /timeout|timed out|超时/i.test(String(raw?.message || '')),
  );
  return {
    outcome: isTimeout ? 'timeout' : 'unknown',
    toastTone: 'warn',
    toastText: isTimeout
      ? `${prefix}保存请求超时，结果待核对，请刷新核对`
      : `${prefix}保存回执未返回，结果待核对，请刷新核对`,
    notice: isTimeout
      ? '保存请求超时，结果待核对；已锁定重复提交，请勿重复提交，请先刷新核对最新配置'
      : '保存回执未返回，结果待核对；已锁定重复提交，请先刷新核对最新配置',
    lockSubmit: true,
    clearDraft: false,
  };
}

export interface PersistedFieldDraft {
  scope: string;
  section: string;
  fieldId: string;
  baseRevision: string;
  value: any;
  outcome?: SettingsSaveOutcome;
  notice?: string;
  updatedAt: number;
}

export interface PendingWriteRecord {
  opId: string;
  scope: string;
  section: string;
  fieldPath: string;
  baselineRevision: string;
  submittedValue: any;
  outcomeKind: PendingWriteOutcomeKind;
  reloadUnconfirmed: boolean;
  notice: string;
  timestamp: number;
  reconcileStatus?: PendingReconcileStatus;
  reconciledServerValue?: any;
  reconciledServerRevision?: string;
  allowAcknowledge?: boolean;
}

export interface PendingReconcileObservation {
  fieldFound: boolean;
  currentValue?: any;
  currentRevision?: string | number | null;
  appliedRevision?: string | number | null;
  reloadState?: string | null;
}

export interface PendingReconcileResult {
  status: PendingReconcileStatus;
  unlockSubmit: boolean;
  clearPending: boolean;
  allowAcknowledge: boolean;
  notice: string;
  serverValue?: any;
  submittedValue: any;
}

// Editable drafts map (decoupled from pending-write locks).
const persistedDrafts = new Map<string, PersistedFieldDraft>();

// Dedicated pending-write ledger keyed by `${scopeKey}\0${section}\0${fieldPath}`.
// Clearing/resetting an editable draft NEVER clears entries in this ledger.
const pendingWrites = new Map<string, PendingWriteRecord>();

let opSeq = 0;

function syncUnsavedDraftFlag(): void {
  if (typeof window === 'undefined') return;
  try {
    (window as any).__irisHasUnsavedDraft = persistedDrafts.size > 0 || pendingWrites.size > 0;
  } catch {
    // ignore restricted globals
  }
}

function revKey(revision: string | number | undefined | null): string {
  return revision === undefined || revision === null ? '' : String(revision);
}

function makeDraftKey(
  scope: string,
  section: string,
  fieldId: string,
  baseRevision: string | number | undefined | null,
): string {
  return JSON.stringify([scope, section, fieldId, revKey(baseRevision)]);
}

function makePendingWriteKey(scope: string, section: string, fieldPath: string): string {
  return `${scope}\0${section}\0${fieldPath}`;
}

function formatDisplayValue(val: any): string {
  if (val === '' || val === null || val === undefined) return '留空';
  if (typeof val === 'boolean') return val ? '开启' : '关闭';
  return String(val);
}

export function valuesEqual(a: any, b: any): boolean {
  if (a === b) return true;
  if (typeof a === 'boolean' || typeof b === 'boolean') {
    return Boolean(a) === Boolean(b);
  }
  if (
    (typeof a === 'number' || typeof b === 'number') &&
    a !== '' &&
    b !== '' &&
    a !== null &&
    b !== null &&
    a !== undefined &&
    b !== undefined
  ) {
    const na = Number(a);
    const nb = Number(b);
    if (Number.isFinite(na) && Number.isFinite(nb)) return na === nb;
  }
  return String(a ?? '') === String(b ?? '');
}

export function setPersistedFieldDraft(
  scope: string,
  section: string,
  fieldId: string,
  baseRevision: string | number | undefined | null,
  value: any,
  meta?: { outcome?: SettingsSaveOutcome; notice?: string },
): void {
  if (!scope || !section || !fieldId) return;
  const normalizedRev = revKey(baseRevision);
  for (const [k, entry] of Array.from(persistedDrafts.entries())) {
    if (entry.scope === scope && entry.section === section && entry.fieldId === fieldId) {
      persistedDrafts.delete(k);
    }
  }
  const key = makeDraftKey(scope, section, fieldId, normalizedRev);
  persistedDrafts.set(key, {
    scope,
    section,
    fieldId,
    baseRevision: normalizedRev,
    value,
    outcome: meta?.outcome,
    notice: meta?.notice,
    updatedAt: Date.now(),
  });
  syncUnsavedDraftFlag();
}

export function getPersistedFieldDraft(
  scope: string,
  section: string,
  fieldId: string,
  baseRevision?: string | number | undefined | null,
): PersistedFieldDraft | undefined {
  if (!scope || !fieldId) return undefined;
  if (section && baseRevision !== undefined) {
    const exact = persistedDrafts.get(makeDraftKey(scope, section, fieldId, baseRevision));
    if (exact) return exact;
  }
  for (const entry of persistedDrafts.values()) {
    if (
      entry.scope === scope &&
      entry.fieldId === fieldId &&
      (!section || entry.section === section)
    ) {
      return entry;
    }
  }
  return undefined;
}

export function getPersistedSectionDrafts(
  scope: string,
  section: string,
): PersistedFieldDraft[] {
  const list: PersistedFieldDraft[] = [];
  for (const entry of persistedDrafts.values()) {
    if (entry.scope === scope && entry.section === section) {
      list.push(entry);
    }
  }
  return list;
}

/**
 * Clears ONLY the editable draft for a field.
 * NEVER clears any active PendingWriteRecord!
 */
export function clearPersistedFieldDraft(
  scope: string,
  section: string,
  fieldId: string,
): void {
  for (const [k, entry] of Array.from(persistedDrafts.entries())) {
    if (
      entry.scope === scope &&
      entry.fieldId === fieldId &&
      (!section || entry.section === section)
    ) {
      persistedDrafts.delete(k);
    }
  }
  syncUnsavedDraftFlag();
}

export function setPendingWrite(input: {
  opId?: string;
  scope: string;
  section: string;
  fieldPath: string;
  baselineRevision: string | number | undefined | null;
  submittedValue: any;
  outcomeKind: PendingWriteOutcomeKind;
  reloadUnconfirmed?: boolean;
  notice: string;
  timestamp?: number;
}): PendingWriteRecord {
  const sec = input.section || 'unknown';
  for (const [k, entry] of Array.from(pendingWrites.entries())) {
    if (entry.scope === input.scope && entry.fieldPath === input.fieldPath) {
      pendingWrites.delete(k);
    }
  }
  const record: PendingWriteRecord = {
    opId: input.opId || `op-${Date.now()}-${++opSeq}`,
    scope: input.scope,
    section: sec,
    fieldPath: input.fieldPath,
    baselineRevision: revKey(input.baselineRevision),
    submittedValue: input.submittedValue,
    outcomeKind: input.outcomeKind,
    reloadUnconfirmed: Boolean(
      input.reloadUnconfirmed ?? input.outcomeKind === 'saved_reload_failed',
    ),
    notice: input.notice,
    timestamp: input.timestamp ?? Date.now(),
    reconcileStatus: undefined,
    reconciledServerValue: undefined,
    reconciledServerRevision: undefined,
    allowAcknowledge: false,
  };
  pendingWrites.set(makePendingWriteKey(input.scope, sec, input.fieldPath), record);
  syncUnsavedDraftFlag();
  return record;
}

export function getPendingWrite(
  scope: string,
  section: string,
  fieldPath: string,
): PendingWriteRecord | undefined {
  if (!scope || !fieldPath) return undefined;
  if (section) {
    const exact = pendingWrites.get(makePendingWriteKey(scope, section, fieldPath));
    if (exact) return exact;
  }
  for (const entry of pendingWrites.values()) {
    if (
      entry.scope === scope &&
      entry.fieldPath === fieldPath &&
      (!section || entry.section === section || entry.section === 'unknown')
    ) {
      return entry;
    }
  }
  return undefined;
}

export function getSectionPendingWrites(
  scope: string,
  section: string,
): PendingWriteRecord[] {
  const list: PendingWriteRecord[] = [];
  for (const entry of pendingWrites.values()) {
    if (entry.scope === scope && entry.section === section) {
      list.push(entry);
    }
  }
  return list;
}

export function clearPendingWrite(
  scope: string,
  section: string,
  fieldPath: string,
): void {
  for (const [k, entry] of Array.from(pendingWrites.entries())) {
    if (
      entry.scope === scope &&
      entry.fieldPath === fieldPath &&
      (!section || entry.section === section || entry.section === 'unknown')
    ) {
      pendingWrites.delete(k);
    }
  }
  syncUnsavedDraftFlag();
}

export function acknowledgePendingWrite(
  scope: string,
  section: string,
  fieldPath: string,
): void {
  clearPendingWrite(scope, section, fieldPath);
}

export function reconcilePendingWrite(
  record: PendingWriteRecord,
  observed: PendingReconcileObservation,
): PendingReconcileResult {
  const currentRev = revKey(observed.currentRevision);
  const appliedRev = revKey(observed.appliedRevision);
  const reloadFailed = observed.reloadState === 'reload_failed';
  const revisionUnapplied = Boolean(
    appliedRev !== '' && currentRev !== '' && appliedRev !== currentRev,
  );

  if (!observed.fieldFound) {
    const notice =
      '刷新后未在最新配置中找到该字段，无法核对写入结果；已保持提交锁定，请检查插件状态后重新核对';
    record.reconcileStatus = 'field_missing';
    record.reconciledServerValue = undefined;
    record.reconciledServerRevision = currentRev;
    record.allowAcknowledge = false;
    record.notice = notice;
    return {
      status: 'field_missing',
      unlockSubmit: false,
      clearPending: false,
      allowAcknowledge: false,
      notice,
      submittedValue: record.submittedValue,
    };
  }

  const matched = valuesEqual(observed.currentValue, record.submittedValue);

  if (matched) {
    if (reloadFailed || revisionUnapplied) {
      const notice = reloadFailed
        ? `值已核对（服务端当前为「${formatDisplayValue(observed.currentValue)}」），但服务端仍报告热重载失败，热重载运行状态待确认；请重启或确认后再解锁新的修改`
        : `值已核对（服务端当前为「${formatDisplayValue(observed.currentValue)}」），但运行中的配置尚未应用最新修订，热重载运行状态待确认；请重启或确认后再解锁新的修改`;
      record.reconcileStatus = 'value_matched_reload_unconfirmed';
      record.reconciledServerValue = observed.currentValue;
      record.reconciledServerRevision = currentRev;
      record.allowAcknowledge = true;
      record.notice = notice;
      return {
        status: 'value_matched_reload_unconfirmed',
        unlockSubmit: false,
        clearPending: false,
        allowAcknowledge: true,
        notice,
        serverValue: observed.currentValue,
        submittedValue: record.submittedValue,
      };
    }

    if (record.outcomeKind === 'saved_reload_failed' || record.reloadUnconfirmed) {
      if (observed.reloadState === 'ok') {
        clearPendingWrite(record.scope, record.section, record.fieldPath);
        return {
          status: 'verified_match',
          unlockSubmit: true,
          clearPending: true,
          allowAcknowledge: false,
          notice: '',
          serverValue: observed.currentValue,
          submittedValue: record.submittedValue,
        };
      }
      const notice = `值已核对（服务端当前为「${formatDisplayValue(observed.currentValue)}」），但热重载运行状态待确认；请确认运行状态或重启生效后再解锁新的修改`;
      record.reconcileStatus = 'value_matched_reload_unconfirmed';
      record.reconciledServerValue = observed.currentValue;
      record.reconciledServerRevision = currentRev;
      record.allowAcknowledge = true;
      record.notice = notice;
      return {
        status: 'value_matched_reload_unconfirmed',
        unlockSubmit: false,
        clearPending: false,
        allowAcknowledge: true,
        notice,
        serverValue: observed.currentValue,
        submittedValue: record.submittedValue,
      };
    }

    clearPendingWrite(record.scope, record.section, record.fieldPath);
    return {
      status: 'verified_match',
      unlockSubmit: true,
      clearPending: true,
      allowAcknowledge: false,
      notice: '',
      serverValue: observed.currentValue,
      submittedValue: record.submittedValue,
    };
  }

  // For an explicit server-rejected version conflict, reloading a strictly newer applied revision
  // resolves the conflict cleanly so the preserved draft is rebased onto the fresh revision.
  if (
    record.outcomeKind === 'conflict' &&
    !reloadFailed &&
    !revisionUnapplied &&
    currentRev !== '' &&
    currentRev !== record.baselineRevision
  ) {
    clearPendingWrite(record.scope, record.section, record.fieldPath);
    return {
      status: 'verified_match',
      unlockSubmit: true,
      clearPending: true,
      allowAcknowledge: false,
      notice: '',
      serverValue: observed.currentValue,
      submittedValue: record.submittedValue,
    };
  }

  const notice = `核对发现值不一致：服务端当前为「${formatDisplayValue(observed.currentValue)}」，原待核对提交值为「${formatDisplayValue(record.submittedValue)}」；已保留当前草稿并保持锁定，请确认后再决定是否继续编辑`;
  record.reconcileStatus = 'value_diverged';
  record.reconciledServerValue = observed.currentValue;
  record.reconciledServerRevision = currentRev;
  record.allowAcknowledge = true;
  record.notice = notice;
  return {
    status: 'value_diverged',
    unlockSubmit: false,
    clearPending: false,
    allowAcknowledge: true,
    notice,
    serverValue: observed.currentValue,
    submittedValue: record.submittedValue,
  };
}

export function clearPersistedSettingsScope(scope?: string): void {
  if (!scope) {
    persistedDrafts.clear();
    pendingWrites.clear();
    syncUnsavedDraftFlag();
    return;
  }
  for (const [k, entry] of Array.from(persistedDrafts.entries())) {
    if (entry.scope === scope) {
      persistedDrafts.delete(k);
    }
  }
  for (const [k, entry] of Array.from(pendingWrites.entries())) {
    if (entry.scope === scope) {
      pendingWrites.delete(k);
    }
  }
  syncUnsavedDraftFlag();
}
