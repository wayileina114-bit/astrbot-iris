import { ref, computed, reactive } from 'vue';
import { useRouter } from 'vue-router';
import { chatApi, configRouteApi } from '@/api/v1';
import { buildWebchatUmoDetails, getStoredSelectedChatConfigId } from '@/utils/chatConfigBinding';
import { getAuthGeneration, isCurrentAuthGeneration } from '@/utils/sessionBoundary';

export interface Session {
    session_id: string;
    display_name: string | null;
    updated_at: string;
    platform_id: string;
    creator: string;
    is_group: number;
    created_at: string;
}

export interface BatchDeleteFailedItem {
    session_id: string;
    reason: string;
}

export interface NewSessionOptions {
    authGeneration?: number;
    isStillValid?: () => boolean;
}

export interface NewSessionResult {
    sessionId: string | null;
    cancelled: boolean;
    applied: boolean;
    stale: boolean;
}

export interface SessionDeleteResult {
    deletedIds: string[];
    failedIds: string[];
    unconfirmedIds: string[];
    refreshFailed: boolean;
    currentSessionDeleted: boolean;
    selectionChangedDuringDelete: boolean;
    selectionStillOnDeleted: boolean;
    targetSessionWasStillActive: boolean;
    deleted_count: number;
    failed_count: number;
    failed_items: BatchDeleteFailedItem[];
    error?: string;
}

export function useSessions(chatboxMode: boolean = false) {
    const router = useRouter();
    const sessions = ref<Session[]>([]);
    const sessionsPagination = reactive({
        page: 0,
        hasMore: false,
        loading: false,
        error: false,
        append: false,
    });
    let sessionsRequestId = 0;
    const selectedSessions = ref<string[]>([]);
    const currSessionId = ref('');
    const pendingSessionId = ref<string | null>(null);
    // 编辑标题相关
    const editTitleDialog = ref(false);
    const editingTitle = ref('');
    const editingSessionId = ref('');

    function readAuthGen(): number {
        return typeof getAuthGeneration === 'function' ? getAuthGeneration() : 0;
    }

    function checkAuthGen(gen: number): boolean {
        return typeof isCurrentAuthGeneration === 'function'
            ? isCurrentAuthGeneration(gen)
            : true;
    }

    const getCurrentSession = computed(() => {
        if (!currSessionId.value) return null;
        return sessions.value.find(s => s.session_id === currSessionId.value);
    });

    async function getSessions(append = false): Promise<boolean> {
        if (append && (sessionsPagination.loading || !sessionsPagination.hasMore)) return true;
        const requestId = ++sessionsRequestId;
        const authGen = readAuthGen();
        const lastPage = append ? sessionsPagination.page + 1 : Math.max(1, sessionsPagination.page);
        const loaded = append ? [...sessions.value] : [];
        sessionsPagination.loading = true;
        sessionsPagination.error = false;
        sessionsPagination.append = append;
        try {
            // Refresh the loaded range after mutations so older visible sessions stay accessible.
            for (let page = append ? lastPage : 1; page <= lastPage; page++) {
                const response = await chatApi.listSessions({ page, page_size: 30 });
                if (requestId !== sessionsRequestId || !checkAuthGen(authGen)) return false;
                if (response.data.status !== 'ok') {
                    throw new Error(response.data.message || 'Failed to load sessions');
                }
                const payload = response.data.data;
                loaded.push(...payload.sessions);
                const hasMore = page * payload.page_size < payload.total;
                if (page === lastPage || !hasMore) {
                    sessions.value = [...new Map(loaded.map(session => [session.session_id, session])).values()];
                    sessionsPagination.page = page;
                    sessionsPagination.hasMore = hasMore;
                    break;
                }
            }
            return true;
        } catch (err: any) {
            if (requestId !== sessionsRequestId || !checkAuthGen(authGen)) return false;
            sessionsPagination.error = true;
            if (err.response?.status === 401) {
                const redirectTarget = chatboxMode ? '/chatbox' : '/chat';
                router.push(`/auth/login?redirect=${encodeURIComponent(redirectTarget)}`);
            }
            console.error(err);
            return false;
        } finally {
            if (requestId === sessionsRequestId) sessionsPagination.loading = false;
        }
    }

    async function newSession(options?: NewSessionOptions): Promise<NewSessionResult> {
        const authGen =
            typeof options?.authGeneration === 'number'
                ? options.authGeneration
                : readAuthGen();
        const isStillValid = () =>
            checkAuthGen(authGen) &&
            (!options?.isStillValid || Boolean(options.isStillValid()));

        try {
            const selectedConfigId = getStoredSelectedChatConfigId();
            const response = await chatApi.createSession();
            if (!isStillValid()) {
                return { sessionId: null, cancelled: true, applied: false, stale: true };
            }
            const sessionId = response.data?.data?.session_id;
            const platformId = response.data?.data?.platform_id;
            if (!sessionId) {
                throw new Error(response.data?.message || 'Failed to create session');
            }

            if (selectedConfigId && selectedConfigId !== 'default' && platformId === 'webchat') {
                if (!isStillValid()) {
                    return { sessionId: null, cancelled: true, applied: false, stale: true };
                }
                try {
                    const umoDetails = buildWebchatUmoDetails(sessionId, false);
                    await configRouteApi.upsert(umoDetails.umo, { config_id: selectedConfigId });
                } catch (err) {
                    console.error('Failed to bind config to session', err);
                }
            }

            if (!isStillValid()) {
                return { sessionId: null, cancelled: true, applied: false, stale: true };
            }

            currSessionId.value = sessionId;

            // 更新 URL
            const basePath = chatboxMode ? '/chatbox' : '/chat';
            router.push(`${basePath}/${sessionId}`);

            // 确保新创建的会话被选中高亮
            selectedSessions.value = [sessionId];

            return { sessionId, cancelled: false, applied: true, stale: false };
        } catch (err) {
            console.error(err);
            throw err;
        }
    }

    function applyDeletedSessionState(deletedIds: string[]) {
        if (!deletedIds.length) return false;
        const deletedSet = new Set(deletedIds);
        const currentSessionDeleted = Boolean(
            currSessionId.value && deletedSet.has(currSessionId.value),
        );
        sessions.value = sessions.value.filter(
            (session) => !deletedSet.has(session.session_id),
        );
        selectedSessions.value = selectedSessions.value.filter(
            (id) => !deletedSet.has(id),
        );
        if (currentSessionDeleted) {
            currSessionId.value = '';
        }
        return currentSessionDeleted;
    }

    function evaluateDeleteSelection(
        deletedIds: string[],
        initialCurrSessionId: string,
        currAfterApply: string,
        currentSessionDeleted: boolean,
        authGen: number,
    ) {
        const deletedSet = new Set(deletedIds);
        const currentNow = currSessionId.value;
        const switchedAfterApply = currentNow !== currAfterApply;
        const switchedToOtherLive =
            Boolean(currentNow) && !deletedSet.has(currentNow) && currentNow !== initialCurrSessionId;
        const selectionChangedDuringDelete =
            !checkAuthGen(authGen) ||
            switchedAfterApply ||
            switchedToOtherLive ||
            (Boolean(initialCurrSessionId) &&
                deletedSet.has(initialCurrSessionId) &&
                Boolean(currentNow) &&
                !deletedSet.has(currentNow));
        const selectionStillOnDeleted = Boolean(
            currentSessionDeleted &&
            checkAuthGen(authGen) &&
            (!currentNow || deletedSet.has(currentNow)),
        );
        return { selectionChangedDuringDelete, selectionStillOnDeleted };
    }

    async function deleteSession(sessionId: string): Promise<SessionDeleteResult> {
        if (!sessionId) {
            return {
                deletedIds: [],
                failedIds: [],
                unconfirmedIds: [],
                refreshFailed: false,
                currentSessionDeleted: false,
                selectionChangedDuringDelete: false,
                selectionStillOnDeleted: false,
                targetSessionWasStillActive: false,
                deleted_count: 0,
                failed_count: 0,
                failed_items: [],
            };
        }
        const authGen = readAuthGen();
        const initialCurrSessionId = currSessionId.value;
        try {
            const response = await chatApi.deleteSession(sessionId);
            if (response?.data?.status !== 'ok') {
                const reason = String(response?.data?.message || 'Failed to delete session');
                return {
                    deletedIds: [],
                    failedIds: [sessionId],
                    unconfirmedIds: [],
                    refreshFailed: false,
                    currentSessionDeleted: false,
                    selectionChangedDuringDelete: currSessionId.value !== initialCurrSessionId,
                    selectionStillOnDeleted: false,
                    targetSessionWasStillActive: false,
                    deleted_count: 0,
                    failed_count: 1,
                    failed_items: [{ session_id: sessionId, reason }],
                    error: reason,
                };
            }
            if (!checkAuthGen(authGen)) {
                return {
                    deletedIds: [sessionId],
                    failedIds: [],
                    unconfirmedIds: [],
                    refreshFailed: false,
                    currentSessionDeleted: false,
                    selectionChangedDuringDelete: true,
                    selectionStillOnDeleted: false,
                    targetSessionWasStillActive: false,
                    deleted_count: 1,
                    failed_count: 0,
                    failed_items: [],
                };
            }
            const targetSessionWasStillActive = currSessionId.value === sessionId;
            const currentSessionDeleted = applyDeletedSessionState([sessionId]);
            const currAfterApply = currSessionId.value;
            const refreshed = await getSessions();
            const { selectionChangedDuringDelete, selectionStillOnDeleted } =
                evaluateDeleteSelection(
                    [sessionId],
                    initialCurrSessionId,
                    currAfterApply,
                    currentSessionDeleted,
                    authGen,
                );
            return {
                deletedIds: [sessionId],
                failedIds: [],
                unconfirmedIds: [],
                refreshFailed: !refreshed,
                currentSessionDeleted,
                selectionChangedDuringDelete,
                selectionStillOnDeleted,
                targetSessionWasStillActive,
                deleted_count: 1,
                failed_count: 0,
                failed_items: [],
            };
        } catch (err: any) {
            console.error(err);
            const reason = String(
                err?.response?.data?.message || err?.message || 'Failed to delete session',
            );
            return {
                deletedIds: [],
                failedIds: [sessionId],
                unconfirmedIds: [],
                refreshFailed: false,
                currentSessionDeleted: false,
                selectionChangedDuringDelete: currSessionId.value !== initialCurrSessionId,
                selectionStillOnDeleted: false,
                targetSessionWasStillActive: false,
                deleted_count: 0,
                failed_count: 1,
                failed_items: [{ session_id: sessionId, reason }],
                error: reason,
            };
        }
    }

    function isBatchDeleteResponseData(data: unknown): data is {
        deleted_count: number;
        failed_count: number;
        failed_items: BatchDeleteFailedItem[];
    } {
        if (!data || typeof data !== 'object') {
            return false;
        }
        const payload = data as Record<string, unknown>;
        return (
            typeof payload.deleted_count === 'number' &&
            Number.isInteger(payload.deleted_count) &&
            payload.deleted_count >= 0 &&
            typeof payload.failed_count === 'number' &&
            Number.isInteger(payload.failed_count) &&
            payload.failed_count >= 0 &&
            Array.isArray(payload.failed_items)
        );
    }

    async function batchDeleteSessions(sessionIds: string[]): Promise<SessionDeleteResult> {
        const uniqueIds = Array.from(new Set(sessionIds.filter(Boolean)));
        if (!uniqueIds.length) {
            return {
                deletedIds: [],
                failedIds: [],
                unconfirmedIds: [],
                refreshFailed: false,
                currentSessionDeleted: false,
                selectionChangedDuringDelete: false,
                selectionStillOnDeleted: false,
                targetSessionWasStillActive: false,
                deleted_count: 0,
                failed_count: 0,
                failed_items: [],
            };
        }
        const authGen = readAuthGen();
        const initialCurrSessionId = currSessionId.value;
        try {
            const response = await chatApi.batchDeleteSessions({ session_ids: uniqueIds });
            if (response?.data?.status !== 'ok') {
                const reason = String(response?.data?.message || 'Failed to batch delete sessions');
                return {
                    deletedIds: [],
                    failedIds: uniqueIds,
                    unconfirmedIds: [],
                    refreshFailed: false,
                    currentSessionDeleted: false,
                    selectionChangedDuringDelete: currSessionId.value !== initialCurrSessionId,
                    selectionStillOnDeleted: false,
                    targetSessionWasStillActive: false,
                    deleted_count: 0,
                    failed_count: uniqueIds.length,
                    failed_items: uniqueIds.map((session_id) => ({ session_id, reason })),
                    error: reason,
                };
            }

            const data = response.data?.data;
            if (!isBatchDeleteResponseData(data)) {
                const reason = 'Invalid batch delete response payload';
                return {
                    deletedIds: [],
                    failedIds: uniqueIds,
                    unconfirmedIds: uniqueIds,
                    refreshFailed: false,
                    currentSessionDeleted: false,
                    selectionChangedDuringDelete: currSessionId.value !== initialCurrSessionId,
                    selectionStillOnDeleted: false,
                    targetSessionWasStillActive: false,
                    deleted_count: 0,
                    failed_count: uniqueIds.length,
                    failed_items: uniqueIds.map((session_id) => ({ session_id, reason })),
                    error: reason,
                };
            }

            const failedItems = data.failed_items;
            const failedSessionIds = new Set(
                failedItems.map(item => item?.session_id).filter(Boolean),
            );
            const matchedFailedCount = uniqueIds.filter(id => failedSessionIds.has(id)).length;
            const countsConsistent =
                data.deleted_count + data.failed_count === uniqueIds.length &&
                data.failed_count === matchedFailedCount &&
                data.failed_count === failedItems.length;

            if (!countsConsistent) {
                const reason =
                    failedItems[0]?.reason ||
                    'Batch delete counts are inconsistent with failed_items';
                const unconfirmedIds = uniqueIds.filter(id => !failedSessionIds.has(id));
                const failedIds = [...uniqueIds];
                for (const item of failedItems) {
                    if (item?.session_id && !failedIds.includes(item.session_id)) {
                        failedIds.push(item.session_id);
                    }
                }
                const combinedFailedItems: BatchDeleteFailedItem[] = [
                    ...failedItems,
                    ...unconfirmedIds.map((session_id) => ({
                        session_id,
                        reason: 'unconfirmed',
                    })),
                ];
                const refreshFailed =
                    checkAuthGen(authGen) && data.deleted_count > 0
                        ? !(await getSessions())
                        : false;
                return {
                    deletedIds: [],
                    failedIds,
                    unconfirmedIds,
                    refreshFailed,
                    currentSessionDeleted: false,
                    selectionChangedDuringDelete:
                        !checkAuthGen(authGen) || currSessionId.value !== initialCurrSessionId,
                    selectionStillOnDeleted: false,
                    targetSessionWasStillActive: false,
                    deleted_count: 0,
                    failed_count: failedIds.length,
                    failed_items: combinedFailedItems,
                    error: reason,
                };
            }

            const deletedIds = uniqueIds.filter(id => !failedSessionIds.has(id));
            const failedIds = uniqueIds.filter(id => failedSessionIds.has(id));
            for (const item of failedItems) {
                if (item?.session_id && !failedIds.includes(item.session_id)) {
                    failedIds.push(item.session_id);
                }
            }

            if (!checkAuthGen(authGen)) {
                return {
                    deletedIds,
                    failedIds,
                    unconfirmedIds: [],
                    refreshFailed: false,
                    currentSessionDeleted: false,
                    selectionChangedDuringDelete: true,
                    selectionStillOnDeleted: false,
                    targetSessionWasStillActive: false,
                    deleted_count: deletedIds.length,
                    failed_count: failedIds.length,
                    failed_items: failedItems,
                    error: failedItems.length ? failedItems[0]?.reason : undefined,
                };
            }

            const targetSessionWasStillActive = Boolean(
                currSessionId.value && deletedIds.includes(currSessionId.value),
            );
            const currentSessionDeleted = applyDeletedSessionState(deletedIds);
            const currAfterApply = currSessionId.value;
            const refreshFailed = deletedIds.length > 0 ? !(await getSessions()) : false;
            const { selectionChangedDuringDelete, selectionStillOnDeleted } =
                evaluateDeleteSelection(
                    deletedIds,
                    initialCurrSessionId,
                    currAfterApply,
                    currentSessionDeleted,
                    authGen,
                );

            return {
                deletedIds,
                failedIds,
                unconfirmedIds: [],
                refreshFailed,
                currentSessionDeleted,
                selectionChangedDuringDelete,
                selectionStillOnDeleted,
                targetSessionWasStillActive,
                deleted_count: deletedIds.length,
                failed_count: failedIds.length,
                failed_items: failedItems,
                error: failedItems.length ? failedItems[0]?.reason : undefined,
            };
        } catch (err: any) {
            console.error(err);
            const reason = String(
                err?.response?.data?.message || err?.message || 'Failed to batch delete sessions',
            );
            return {
                deletedIds: [],
                failedIds: uniqueIds,
                unconfirmedIds: [],
                refreshFailed: false,
                currentSessionDeleted: false,
                selectionChangedDuringDelete: currSessionId.value !== initialCurrSessionId,
                selectionStillOnDeleted: false,
                targetSessionWasStillActive: false,
                deleted_count: 0,
                failed_count: uniqueIds.length,
                failed_items: uniqueIds.map((session_id) => ({ session_id, reason })),
                error: reason,
            };
        }
    }

    function showEditTitleDialog(sessionId: string, title: string) {
        editingSessionId.value = sessionId;
        editingTitle.value = title || '';
        editTitleDialog.value = true;
    }

    async function saveTitle() {
        if (!editingSessionId.value) return;

        const trimmedTitle = editingTitle.value.trim();
        try {
            await chatApi.updateSession(editingSessionId.value, {
                display_name: trimmedTitle,
            });

            // 更新本地会话标题
            const session = sessions.value.find(s => s.session_id === editingSessionId.value);
            if (session) {
                session.display_name = trimmedTitle;
            }
            editTitleDialog.value = false;
        } catch (err) {
            console.error('重命名会话失败:', err);
        }
    }

    function updateSessionTitle(sessionId: string, title: string) {
        const session = sessions.value.find(s => s.session_id === sessionId);
        if (session) {
            session.display_name = title;
        }
    }

    function newChat(closeMobileSidebar?: () => void) {
        currSessionId.value = '';
        selectedSessions.value = [];
        
        const basePath = chatboxMode ? '/chatbox' : '/chat';
        router.push(basePath);
        
        if (closeMobileSidebar) {
            closeMobileSidebar();
        }
    }

    return {
        sessions,
        sessionsPagination,
        selectedSessions,
        currSessionId,
        pendingSessionId,
        editTitleDialog,
        editingTitle,
        editingSessionId,
        getCurrentSession,
        getSessions,
        newSession,
        deleteSession,
        batchDeleteSessions,
        showEditTitleDialog,
        saveTitle,
        updateSessionTitle,
        newChat
    };
}
