import { ref, reactive, shallowRef, computed, isRef, type Ref } from 'vue';
import { fileApi } from '@/api/v1';
import { useChunkedUpload } from '@/composables/useChunkedUpload';
import { getAuthGeneration, isCurrentAuthGeneration } from '@/utils/sessionBoundary';

// Files at or above this size use resumable chunked upload instead of a
// single multipart POST.
const CHUNKED_UPLOAD_THRESHOLD = 32 * 1024 * 1024;
const DEFAULT_SESSION_KEY = '__default__';

export interface StagedFileInfo {
    attachment_id: string;
    filename: string;
    original_name: string;
    url: string;  // blob URL for preview
    type: string;  // image, record, file, video
    signature?: string;
    bytes?: number;
    sessionKey?: string;
    authGeneration?: number;
}

export interface FailedUploadView {
    name: string;
    size: number;
    error: string;
}

export interface ActiveUploadView {
    name: string;
    size: number;
    percent: number;
}

export interface UseMediaHandlingOptions {
    sessionKey?: Ref<string> | (() => string);
    getAuthGeneration?: () => number;
    isCurrentAuthGeneration?: (gen: number) => boolean;
}

interface UploadEntry {
    file: File;
    signature: string;
    uploader: ReturnType<typeof useChunkedUpload>;
    sessionKey: string;
    authGeneration: number;
}

export function useMediaHandling(options: UseMediaHandlingOptions = {}) {
    const readAuthGen = () =>
        typeof options.getAuthGeneration === 'function'
            ? options.getAuthGeneration()
            : typeof getAuthGeneration === 'function'
                ? getAuthGeneration()
                : 0;
    const checkAuthGen = (gen: number) =>
        typeof options.isCurrentAuthGeneration === 'function'
            ? options.isCurrentAuthGeneration(gen)
            : typeof isCurrentAuthGeneration === 'function'
                ? isCurrentAuthGeneration(gen)
                : true;

    const getActiveSessionKey = (): string => {
        if (!options.sessionKey) return DEFAULT_SESSION_KEY;
        const raw = isRef(options.sessionKey)
            ? options.sessionKey.value
            : options.sessionKey();
        return raw || DEFAULT_SESSION_KEY;
    };

    const bucketsBySession = reactive<Record<string, StagedFileInfo[]>>({});
    const mediaCache = ref<Record<string, string>>({});
    const pendingFileSignaturesBySession = new Map<string, Set<string>>();
    // shallowRef: entries hold uploader instances whose internal refs must
    // stay intact (a deep ref() would unwrap them), so updates reassign.
    const failedUploads = shallowRef<UploadEntry[]>([]);
    const activeUploads = shallowRef<UploadEntry[]>([]);

    function getSessionBucket(sessionKey: string): StagedFileInfo[] {
        if (!bucketsBySession[sessionKey]) {
            bucketsBySession[sessionKey] = [];
        }
        return bucketsBySession[sessionKey];
    }

    function getPendingSignatureSet(sessionKey: string): Set<string> {
        let set = pendingFileSignaturesBySession.get(sessionKey);
        if (!set) {
            set = new Set<string>();
            pendingFileSignaturesBySession.set(sessionKey, set);
        }
        return set;
    }

    const stagedFiles = computed<StagedFileInfo[]>(() => {
        const key = getActiveSessionKey();
        return bucketsBySession[key] || [];
    });

    const currentSessionFailedUploads = computed<UploadEntry[]>(() => {
        const key = getActiveSessionKey();
        return failedUploads.value.filter(entry => entry.sessionKey === key);
    });

    const currentSessionActiveUploads = computed<UploadEntry[]>(() => {
        const key = getActiveSessionKey();
        return activeUploads.value.filter(entry => entry.sessionKey === key);
    });

    // Display-only projection of failed uploads for the input area.
    const failedUploadViews = computed<FailedUploadView[]>(() =>
        currentSessionFailedUploads.value.map(entry => ({
            name: entry.file.name,
            size: entry.file.size,
            error: entry.uploader.errorMessage.value
        }))
    );

    // Display-only projection of in-flight uploads (progress chips).
    const activeUploadViews = computed<ActiveUploadView[]>(() =>
        currentSessionActiveUploads.value.map(entry => ({
            name: entry.file.name,
            size: entry.file.size,
            percent: entry.uploader.percent.value
        }))
    );

    async function getFileSignature(file: File): Promise<string> {
        if (crypto?.subtle) {
            // Digest per block, then digest the concatenated block digests.
            // The signature is only used for in-session dedup and never
            // leaves the browser, so it does not need to be the canonical
            // SHA-256 of the whole file — only stable per file. This keeps
            // memory bounded at BLOCK bytes regardless of file size.
            const BLOCK = 8 * 1024 * 1024;
            const blockHashes: Uint8Array[] = [];
            for (let offset = 0; offset < file.size; offset += BLOCK) {
                const buf = await file.slice(offset, offset + BLOCK).arrayBuffer();
                blockHashes.push(new Uint8Array(await crypto.subtle.digest('SHA-256', buf)));
            }
            const combined = new Uint8Array(blockHashes.length * 32);
            blockHashes.forEach((h, i) => combined.set(h, i * 32));
            const digest = await crypto.subtle.digest('SHA-256', combined);
            const hash = Array.from(new Uint8Array(digest))
                .map(byte => byte.toString(16).padStart(2, '0'))
                .join('');
            return `sha256m:${hash}`;
        }

        return `meta:${file.name}:${file.size}:${file.type}:${file.lastModified}`;
    }

    function isDuplicateFile(signature: string, sessionKey: string) {
        const pending = pendingFileSignaturesBySession.get(sessionKey);
        const bucket = bucketsBySession[sessionKey] || [];
        return (
            Boolean(pending?.has(signature)) ||
            bucket.some(file => file.signature === signature) ||
            failedUploads.value.some(
                entry => entry.sessionKey === sessionKey && entry.signature === signature,
            )
        );
    }

    async function getMediaFile(filename: string): Promise<string> {
        if (mediaCache.value[filename]) {
            return mediaCache.value[filename];
        }

        const authGen = readAuthGen();
        try {
            const response = await fileApi.getByName(filename);
            if (!checkAuthGen(authGen)) {
                return '';
            }
            const blobUrl = URL.createObjectURL(response.data);
            if (!checkAuthGen(authGen)) {
                URL.revokeObjectURL(blobUrl);
                return '';
            }
            mediaCache.value[filename] = blobUrl;
            return blobUrl;
        } catch (error) {
            console.error('Error fetching media file:', error);
            return '';
        }
    }

    function stageUploaded(
        file: File,
        data: any,
        signature: string,
        sessionKey: string,
        authGeneration: number,
    ): StagedFileInfo | undefined {
        const previewUrl = URL.createObjectURL(file);
        if (!checkAuthGen(authGeneration)) {
            if (previewUrl.startsWith('blob:')) {
                URL.revokeObjectURL(previewUrl);
            }
            return undefined;
        }
        const stagedFile: StagedFileInfo = {
            attachment_id: data.attachment_id,
            filename: data.filename,
            original_name: file.name,
            url: previewUrl,
            type: data.type,
            signature,
            bytes: typeof file.size === 'number' ? file.size : 0,
            sessionKey,
            authGeneration,
        };
        getSessionBucket(sessionKey).push(stagedFile);
        return stagedFile;
    }

    async function uploadStagedFile(
        file: File,
        explicitSessionKey?: string,
    ): Promise<StagedFileInfo | undefined> {
        const sessionKey = explicitSessionKey || getActiveSessionKey();
        const authGeneration = readAuthGen();
        const signature = await getFileSignature(file);
        if (!checkAuthGen(authGeneration)) return undefined;
        if (isDuplicateFile(signature, sessionKey)) return undefined;

        const pendingSet = getPendingSignatureSet(sessionKey);
        pendingSet.add(signature);
        try {
            if (file.size >= CHUNKED_UPLOAD_THRESHOLD) {
                return await uploadChunkedStagedFile(
                    file,
                    signature,
                    sessionKey,
                    authGeneration,
                );
            }
            const formData = new FormData();
            formData.append('file', file);
            const response = await fileApi.upload(formData);
            if (!checkAuthGen(authGeneration)) {
                return undefined;
            }
            return stageUploaded(
                file,
                response.data.data,
                signature,
                sessionKey,
                authGeneration,
            );
        } catch (err) {
            console.error('Error uploading file:', err);
            return undefined;
        } finally {
            pendingSet.delete(signature);
            if (pendingSet.size === 0) {
                pendingFileSignaturesBySession.delete(sessionKey);
            }
        }
    }

    // Large files go through the resumable chunked upload endpoints; a
    // failure keeps the session entry so the user can resume from the
    // last received chunk instead of starting over.
    async function uploadChunkedStagedFile(
        file: File,
        signature: string,
        sessionKey: string,
        authGeneration: number,
    ): Promise<StagedFileInfo | undefined> {
        const uploader = useChunkedUpload({
            initUpload: ({ filename, total_size }) =>
                fileApi.initUpload({ filename, total_size, content_type: file.type }),
            uploadChunk: fileApi.uploadChunk,
            completeUpload: fileApi.completeUpload,
            abortUpload: fileApi.abortUpload,
            statusUpload: fileApi.statusUpload
        });
        const entry: UploadEntry = {
            file,
            signature,
            uploader,
            sessionKey,
            authGeneration,
        };
        activeUploads.value = [...activeUploads.value, entry];
        const result = await uploader.start(file);
        activeUploads.value = activeUploads.value.filter(e => e !== entry);
        if (!checkAuthGen(authGeneration)) {
            return undefined;
        }
        if (result) {
            return stageUploaded(file, result, signature, sessionKey, authGeneration);
        }
        if (uploader.status.value === 'error') {
            failedUploads.value = [...failedUploads.value, entry];
        }
        return undefined;
    }

    function cancelActiveUpload(index: number) {
        const entry = currentSessionActiveUploads.value[index];
        if (!entry) return;
        // The start() promise settles as cancelled; the entry is removed by
        // the settle path in uploadChunkedStagedFile.
        void entry.uploader.cancel();
    }

    async function retryFailedUpload(index: number): Promise<StagedFileInfo | undefined> {
        const entry = currentSessionFailedUploads.value[index];
        if (!entry) return undefined;
        if (!checkAuthGen(entry.authGeneration)) {
            failedUploads.value = failedUploads.value.filter(e => e !== entry);
            return undefined;
        }
        // Move to active: blocks a second click from running resume()
        // concurrently on the same session and shows live progress.
        failedUploads.value = failedUploads.value.filter(e => e !== entry);
        activeUploads.value = [...activeUploads.value, entry];
        const result = await entry.uploader.resume();
        activeUploads.value = activeUploads.value.filter(e => e !== entry);
        if (!checkAuthGen(entry.authGeneration)) {
            return undefined;
        }
        if (!result) {
            if (entry.uploader.status.value === 'error') {
                failedUploads.value = [...failedUploads.value, entry];
            }
            return undefined;
        }
        return stageUploaded(
            entry.file,
            result,
            entry.signature,
            entry.sessionKey,
            entry.authGeneration,
        );
    }

    async function discardFailedUpload(index: number) {
        const entry = currentSessionFailedUploads.value[index];
        if (!entry) return;
        failedUploads.value = failedUploads.value.filter(e => e !== entry);
        await entry.uploader.cancel();
    }

    async function processAndUploadImage(file: File, sessionKey?: string) {
        return uploadStagedFile(file, sessionKey);
    }

    async function processAndUploadFile(file: File, sessionKey?: string) {
        return uploadStagedFile(file, sessionKey);
    }

    async function handlePaste(event: ClipboardEvent) {
        const items = event.clipboardData?.items;
        if (!items) return;
        const sessionKey = getActiveSessionKey();

        for (let i = 0; i < items.length; i++) {
            if (items[i].type.indexOf('image') !== -1) {
                const file = items[i].getAsFile();
                if (file) {
                    await processAndUploadImage(file, sessionKey);
                }
            }
        }
    }

    function removeImage(index: number) {
        const bucket = bucketsBySession[getActiveSessionKey()];
        if (!bucket) return;
        // 找到第 index 个图片类型的文件
        let imageCount = 0;
        for (let i = 0; i < bucket.length; i++) {
            if (bucket[i].type === 'image') {
                if (imageCount === index) {
                    const fileToRemove = bucket[i];
                    if (fileToRemove.url.startsWith('blob:')) {
                        URL.revokeObjectURL(fileToRemove.url);
                    }
                    bucket.splice(i, 1);
                    return;
                }
                imageCount++;
            }
        }
    }

    function removeAudio() {
        const bucket = bucketsBySession[getActiveSessionKey()];
        if (!bucket) return;
        for (let i = bucket.length - 1; i >= 0; i--) {
            if (bucket[i].type !== 'record') continue;

            const fileToRemove = bucket[i];
            if (fileToRemove.url.startsWith('blob:')) {
                URL.revokeObjectURL(fileToRemove.url);
            }
            bucket.splice(i, 1);
        }
    }

    function removeFile(index: number) {
        const bucket = bucketsBySession[getActiveSessionKey()];
        if (!bucket) return;
        // Find the requested non-image, non-audio attachment.
        let fileCount = 0;
        for (let i = 0; i < bucket.length; i++) {
            if (
                bucket[i].type !== 'image' &&
                bucket[i].type !== 'record'
            ) {
                if (fileCount === index) {
                    const fileToRemove = bucket[i];
                    if (fileToRemove.url.startsWith('blob:')) {
                        URL.revokeObjectURL(fileToRemove.url);
                    }
                    bucket.splice(i, 1);
                    return;
                }
                fileCount++;
            }
        }
    }

    function clearStaged(
        options: { revokeUrls?: boolean; sessionKey?: string } = {},
    ) {
        const { revokeUrls = true, sessionKey = getActiveSessionKey() } = options;
        const bucket = bucketsBySession[sessionKey];
        if (!bucket) return;
        if (revokeUrls) {
            bucket.forEach(file => {
                if (file.url.startsWith('blob:')) {
                    URL.revokeObjectURL(file.url);
                }
            });
        }
        bucketsBySession[sessionKey] = [];
    }

    function consumeStagedFiles(
        sessionKey: string,
        fileIds: string[],
        options: { transferOwnership?: boolean } = {},
    ): StagedFileInfo[] {
        const { transferOwnership = false } = options;
        const key = sessionKey || DEFAULT_SESSION_KEY;
        const bucket = bucketsBySession[key];
        if (!bucket || !fileIds.length) return [];
        const idSet = new Set(fileIds);
        const consumed: StagedFileInfo[] = [];
        const remaining: StagedFileInfo[] = [];
        for (const file of bucket) {
            if (idSet.has(file.attachment_id)) {
                consumed.push(file);
                if (!transferOwnership && file.url.startsWith('blob:')) {
                    URL.revokeObjectURL(file.url);
                }
            } else {
                remaining.push(file);
            }
        }
        bucketsBySession[key] = remaining;
        return consumed;
    }

    function clearAllStagedForAuthChange() {
        for (const entry of activeUploads.value) {
            void entry.uploader.cancel();
        }
        for (const entry of failedUploads.value) {
            void entry.uploader.cancel();
        }
        activeUploads.value = [];
        failedUploads.value = [];
        pendingFileSignaturesBySession.clear();
        for (const key of Object.keys(bucketsBySession)) {
            for (const file of bucketsBySession[key] || []) {
                if (file.url.startsWith('blob:')) {
                    URL.revokeObjectURL(file.url);
                }
            }
            delete bucketsBySession[key];
        }
        cleanupMediaCache();
    }

    function getStagedFilesForSession(sessionKey: string): StagedFileInfo[] {
        return [...(bucketsBySession[sessionKey || DEFAULT_SESSION_KEY] || [])];
    }

    function cleanupMediaCache() {
        Object.values(mediaCache.value).forEach(url => {
            if (url.startsWith('blob:')) {
                URL.revokeObjectURL(url);
            }
        });
        mediaCache.value = {};
    }

    // 计算属性：获取图片的 URL 列表（用于预览）
    const stagedImagesUrl = computed(() =>
        stagedFiles.value.filter(f => f.type === 'image').map(f => f.url)
    );

    const stagedAudioUrl = computed(() =>
        stagedFiles.value.find(f => f.type === 'record')?.url || ''
    );

    // 计算属性：获取非图片文件列表
    const stagedNonImageFiles = computed(() =>
        stagedFiles.value.filter(f => f.type !== 'image' && f.type !== 'record')
    );

    return {
        stagedImagesUrl,
        stagedAudioUrl,
        stagedFiles,
        stagedNonImageFiles,
        failedUploadViews,
        activeUploadViews,
        getMediaFile,
        processAndUploadImage,
        processAndUploadFile,
        handlePaste,
        removeImage,
        removeAudio,
        removeFile,
        retryFailedUpload,
        discardFailedUpload,
        cancelActiveUpload,
        clearStaged,
        consumeStagedFiles,
        clearAllStagedForAuthChange,
        getStagedFilesForSession,
        cleanupMediaCache
    };
}
