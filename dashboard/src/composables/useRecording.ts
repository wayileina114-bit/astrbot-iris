import { computed, getCurrentInstance, onBeforeUnmount, ref } from 'vue';

export type RecordingState = 'idle' | 'requesting' | 'recording' | 'stopping';

function stopStreamTracks(stream: MediaStream | null | undefined) {
    if (!stream) return;
    try {
        stream.getTracks().forEach((track) => {
            try {
                track.stop();
            } catch {
                // ignore already stopped tracks
            }
        });
    } catch {
        // ignore broken streams
    }
}

export function useRecording() {
    const recordingState = ref<RecordingState>('idle');
    const isRecording = computed(() => recordingState.value === 'recording');
    const isRequesting = computed(() => recordingState.value === 'requesting');
    const audioChunks = ref<Blob[]>([]);
    const mediaRecorder = ref<MediaRecorder | null>(null);

    let requestId = 0;
    let activeStream: MediaStream | null = null;
    let pendingStopSettle: ((file: File | null) => void) | null = null;
    let activeContext: { sessionKey?: string; authGeneration?: number } | null = null;

    function getSupportedMimeType(): string {
        const candidates = [
            'audio/webm;codecs=opus',
            'audio/webm',
            'audio/ogg;codecs=opus',
            'audio/ogg',
            'audio/mp4',
            'audio/wav'
        ];

        if (typeof MediaRecorder === 'undefined' || !MediaRecorder.isTypeSupported) {
            return '';
        }

        return candidates.find(type => MediaRecorder.isTypeSupported(type)) || '';
    }

    function getRecordingMimeType(): string {
        const chunkType = audioChunks.value.find(chunk => chunk.type)?.type;
        return chunkType || mediaRecorder.value?.mimeType || 'audio/webm';
    }

    function getRecordingFilename(mimeType: string): string {
        const extensionMap: Record<string, string> = {
            'audio/webm': 'webm',
            'audio/webm;codecs=opus': 'webm',
            'audio/ogg': 'ogg',
            'audio/ogg;codecs=opus': 'ogg',
            'audio/mp4': 'm4a',
            'audio/mpeg': 'mp3',
            'audio/wav': 'wav'
        };
        const normalizedMimeType = mimeType.toLowerCase();
        const extension = extensionMap[normalizedMimeType] || normalizedMimeType.split('/')[1]?.split(';')[0] || 'webm';
        const id = crypto.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
        return `${id}.${extension}`;
    }

    function teardownActiveMedia() {
        const recorder = mediaRecorder.value;
        mediaRecorder.value = null;
        if (recorder) {
            recorder.ondataavailable = null;
            recorder.onstop = null;
            recorder.onerror = null;
            stopStreamTracks(recorder.stream);
            try {
                if (recorder.state !== 'inactive') {
                    recorder.stop();
                }
            } catch {
                // ignore stop errors during teardown
            }
        }
        if (activeStream) {
            stopStreamTracks(activeStream);
            activeStream = null;
        }
        audioChunks.value = [];
    }

    function cancelRecording(onCancel?: (label: string) => void) {
        requestId += 1;
        activeContext = null;
        teardownActiveMedia();
        recordingState.value = 'idle';
        if (pendingStopSettle) {
            const settle = pendingStopSettle;
            pendingStopSettle = null;
            settle(null);
        }
        if (onCancel) {
            onCancel('聊天输入框');
        }
    }

    function getActiveRecordingContext() {
        return activeContext ? { ...activeContext } : null;
    }

    async function startRecording(
        onStart?: (label: string) => void,
        context?: { sessionKey?: string; authGeneration?: number },
    ): Promise<boolean> {
        const currentRequestId = ++requestId;
        activeContext = context ? { ...context } : null;
        teardownActiveMedia();
        if (pendingStopSettle) {
            const settle = pendingStopSettle;
            pendingStopSettle = null;
            settle(null);
        }

        if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
            recordingState.value = 'idle';
            throw new Error('Audio recording is not supported in this browser');
        }

        recordingState.value = 'requesting';

        let stream: MediaStream;
        try {
            stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        } catch (error) {
            if (currentRequestId !== requestId) {
                return false;
            }
            console.error('Failed to start recording:', error);
            recordingState.value = 'idle';
            throw error;
        }

        if (currentRequestId !== requestId || recordingState.value !== 'requesting') {
            stopStreamTracks(stream);
            return false;
        }

        activeStream = stream;
        try {
            const mimeType = getSupportedMimeType();
            const recorder = new MediaRecorder(
                stream,
                mimeType ? { mimeType } : undefined
            );
            mediaRecorder.value = recorder;

            recorder.ondataavailable = (event) => {
                if (currentRequestId !== requestId || mediaRecorder.value !== recorder) {
                    return;
                }
                if (event.data.size > 0) {
                    audioChunks.value.push(event.data);
                }
            };

            recorder.start();
            if (currentRequestId !== requestId) {
                teardownActiveMedia();
                return false;
            }

            recordingState.value = 'recording';
            if (onStart) {
                onStart('录音中...');
            }
            return true;
        } catch (error) {
            stopStreamTracks(stream);
            if (activeStream === stream) {
                activeStream = null;
            }
            if (currentRequestId === requestId) {
                teardownActiveMedia();
                recordingState.value = 'idle';
            }
            console.error('Failed to start recording:', error);
            throw error;
        }
    }

    async function stopRecording(onStop?: (label: string) => void): Promise<File | null> {
        return new Promise((resolve, reject) => {
            const recorder = mediaRecorder.value;
            if (recordingState.value !== 'recording' || !recorder) {
                reject(new Error('No media recorder'));
                return;
            }

            const stopRequestId = requestId;
            recordingState.value = 'stopping';
            pendingStopSettle = resolve;

            if (onStop) {
                onStop('聊天输入框');
            }

            const finishCleanup = () => {
                stopStreamTracks(recorder.stream);
                if (activeStream === recorder.stream) {
                    activeStream = null;
                }
                if (mediaRecorder.value === recorder) {
                    mediaRecorder.value = null;
                }
                if (pendingStopSettle === resolve) {
                    pendingStopSettle = null;
                }
                if (stopRequestId === requestId) {
                    recordingState.value = 'idle';
                }
            };

            recorder.onstop = () => {
                const mimeType = getRecordingMimeType();
                const chunks = audioChunks.value;
                audioChunks.value = [];
                finishCleanup();

                if (stopRequestId !== requestId) {
                    resolve(null);
                    return;
                }

                const audioBlob = new Blob(chunks, { type: mimeType });
                if (!audioBlob.size) {
                    reject(new Error('Recording is empty'));
                    return;
                }

                const filename = getRecordingFilename(mimeType);
                const audioFile = new File([audioBlob], filename, {
                    type: mimeType,
                    lastModified: Date.now()
                });
                resolve(audioFile);
            };

            recorder.onerror = (event) => {
                audioChunks.value = [];
                finishCleanup();
                if (stopRequestId !== requestId) {
                    resolve(null);
                    return;
                }
                reject(event);
            };

            try {
                recorder.stop();
            } catch (error) {
                audioChunks.value = [];
                finishCleanup();
                if (stopRequestId !== requestId) {
                    resolve(null);
                    return;
                }
                reject(error);
            }
        });
    }

    if (getCurrentInstance()) {
        onBeforeUnmount(() => {
            cancelRecording();
        });
    }

    return {
        recordingState,
        isRecording,
        isRequesting,
        startRecording,
        stopRecording,
        cancelRecording,
        getActiveRecordingContext
    };
}
