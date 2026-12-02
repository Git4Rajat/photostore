export interface AppConfig {
    apiBaseUrl?: string;
    uploadBaseUrl?: string;
    /** Base URL for the dedicated `indexer` container app (workbench action
     * history logging, see routes/tools.py) -- falls back to apiBaseUrl when
     * no separate indexer deployment exists for this environment. */
    indexerApiBaseUrl?: string;
    /** Base URL for the dedicated `recovery` container app (Tools/Workbench
     * recovery actions, see routes/admin.py) -- falls back to apiBaseUrl when
     * no separate recovery deployment exists for this environment. */
    recoveryApiBaseUrl?: string;
    /** Base URL for the dedicated `archive` container app (whole-library
     * deletion/export/clean and public share-link routes -- see
     * routes/library_operations.py and routes/public.py) -- falls back
     * to apiBaseUrl when no separate archive deployment exists for this
     * environment. */
    archiveApiBaseUrl?: string;
    spaBaseUrl?: string;
    azureAdTenantId?: string;
    azureAdClientId?: string;
    azureAdApiScope?: string;
    authMode?: string;
    arcFaceModelUrl?: string;
    arcFaceWasmPath?: string;
    buildTimestamp?: string;
    /** Deploy-time processing mode: 'browser' (default, today's behavior) runs
     * OCR/face/vision/geo only client-side; 'backend' skips client-side AI
     * entirely and relies on the vision container; 'both' does both and
     * whichever result lands first wins (see storage_utils._step_locked_done
     * and the processing-lease claim in app.py). */
    processingMode?: 'browser' | 'backend' | 'both';
    /** Default-off upload preparation, independent of browser AI processing. */
    browserUploadPreparation?: boolean;
    /** Prepare several photos at once on desktop-class devices (default on; false restores the old limits). */
    uploadPreparationParallel?: boolean;
    /** Original block size: 'dynamic' (default) follows the measured link speed from 8 MB; 'fixed' uses uploadBlockBytes. */
    uploadBlockMode?: 'dynamic' | 'fixed';
    uploadBlockBytes?: number;
    /** Upload lane count: 'dynamic' (default) follows the measured throughput from the profile's count; 'fixed' keeps that count. */
    uploadLaneMode?: 'dynamic' | 'fixed';
    /** Deployment opt-in; durable per-library ownership is still discovered by Upload. */
    uploadWaveExecutionEnabled?: boolean;
}

declare global {
    interface Window {
        __APP_CONFIG__?: AppConfig;
    }
}

export const getRuntimeConfig = (): AppConfig => (
    typeof window !== 'undefined' ? (window.__APP_CONFIG__ || {}) : {}
);
