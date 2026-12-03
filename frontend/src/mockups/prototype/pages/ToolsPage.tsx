import React, { useEffect, useState } from 'react';
import { ChevronLeft, Maximize2 as ArrowsPointingOutIcon } from 'lucide-react';
import { CheckGlyph, ChevGlyph, InfoGlyph } from '../components/RedesignIcons';
import { useStore } from '../store';
import WorkbenchGrid from '../components/WorkbenchGrid';
import StuckWavesCard from '../components/StuckWavesCard';
import BottomSheet from '../components/BottomSheet';
import { StackWidget } from '../components/WidgetStack';
import { Spinner } from '../components/bits';
import { useAppServices } from '../../../components/AppServicesProvider';
import type { BrowserProcessingAction } from '../../../components/AppServicesProvider';
import { get, getTools, postTools, postAdmin } from '../../../services/apiClient';
import { getRuntimeConfig } from '../../../config/appConfig';
import { confirmDialog } from '../../../components/shared/dialogs';
import {
    describeQueueResult, describeStatusResult, failureReason, runBackfillBatches,
    type ActionResult, type BackfillBatch, type QueueResponse,
} from '../toolsActions';
import {
    BACKFILL_PATH, INDEX_KINDS, REPAIRS, REPAIR_GROUPS, STEP_ACTIONS, TOOLS_SECTIONS,
    confirmCopy, describeHistoryEntry, indexNeedsAttention, indexPill,
    type HistoryEntry, type IndexDetail, type Pill, type RepairDef, type ToolsSection,
} from '../toolsCatalog';

// Steps that need the on-device AI model; selecting one triggers a model load so
// the run isn't silently stuck at 'pending' waiting for a model that never loads.
const AI_STEPS = new Set<BrowserProcessingAction>(['ocr', 'vision', 'faces']);

type IndexStatusMap = Record<string, IndexDetail>;
const INDEX_STATUS_POLL_MS = 8000;
const PHONE_QUERY = '(max-width: 620px)';

interface VerifyFaceIndexResult {
    checked: number;
    mismatches: number;
    errors: number;
    results: Array<{
        filename: string;
        beforeFaceIds?: string[] | null;
        afterFaceIds?: string[] | null;
        mismatch?: boolean;
        error?: string;
    }>;
}

interface PeopleDiagnostic {
    totalFaces: number;
    acceptedForClustering: number;
    rejectedFaces: number;
    suspiciousFaces: number;
    staleEmbeddingVersionFaces: number;
    noEmbeddingFaces: number;
    unassignedFaces: number;
    confirmedFaces: number;
    totalPeople: number;
    clusteringConfiguration: {
        browserOnlyProcessing: boolean;
        clusteringQueueAvailable: boolean;
        activeClusteringJob?: boolean;
    };
    recommendation?: string;
}

const usePhone = (): boolean => {
    const [phone, setPhone] = useState(() => typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia(PHONE_QUERY).matches);
    useEffect(() => {
        if (typeof window.matchMedia !== 'function') return undefined;
        const list = window.matchMedia(PHONE_QUERY);
        const update = () => setPhone(list.matches);
        update();
        list.addEventListener?.('change', update);
        return () => list.removeEventListener?.('change', update);
    }, []);
    return phone;
};

const PillView: React.FC<{ pill: Pill }> = ({ pill }) => (
    <span className={`tl-pill ${pill.tone}`}>
        {pill.tone === 'ok' && <CheckGlyph aria-hidden="true" />}{pill.text}
    </span>
);

const Group: React.FC<{ title: string; note?: string; danger?: boolean; children: React.ReactNode }> = ({ title, note, danger, children }) => (
    <section>
        <h2 className={`tl-head${danger ? ' dan' : ''}`}>{title}{note && <small>{note}</small>}</h2>
        {children}
    </section>
);

/** Tools: five jobs for looking after the library. Tabs on a desktop, a list of pages on a phone. */
const ToolsPage: React.FC = () => {
    const { toast, route, navigate, totalPhotos, libraryName } = useStore();
    const {
        activeJobs, clusteringActive, clusteringStatusLabel, ipworkActive, ipworkStatusLabel,
        startBrowserProcessing, browserProcessingActive, browserAiModelState, loadBrowserAiModel,
    } = useAppServices();
    const backendMode = getRuntimeConfig().processingMode === 'backend';
    const phone = usePhone();
    const workbenchFilenames = (route.params.filenames ?? '').split(',').map((f) => f.trim()).filter(Boolean);
    // null is the phone's list of jobs; a desktop always has one tab open.
    const [section, setSection] = useState<ToolsSection | null>(workbenchFilenames.length ? 'Workbench' : null);
    const current: ToolsSection | null = phone ? section : (section ?? 'Health');
    const [steps, setSteps] = useState<string[]>(['Text in photos', 'Faces']);
    const [wbSteps, setWbSteps] = useState<string[]>(['Text in photos', 'Faces']);
    const [wbSelection, setWbSelection] = useState<string[]>(workbenchFilenames);
    const [history, setHistory] = useState<HistoryEntry[]>([]);
    const [historyLoading, setHistoryLoading] = useState(false);
    const [reselectingId, setReselectingId] = useState<string | null>(null);
    const [diagnostic, setDiagnostic] = useState<PeopleDiagnostic | null>(null);
    const [diagnosticLoading, setDiagnosticLoading] = useState(false);
    const [verifyInput, setVerifyInput] = useState('');
    const [verifyResult, setVerifyResult] = useState<VerifyFaceIndexResult | null>(null);
    const [verifyLoading, setVerifyLoading] = useState(false);
    const [indexStatus, setIndexStatus] = useState<IndexStatusMap>({});
    // False until the first status response, so a cold indexer reads as
    // "checking" instead of claiming every index is "not built".
    const [indexStatusLoaded, setIndexStatusLoaded] = useState(false);
    const [rebuildingIndex, setRebuildingIndex] = useState<string | null>(null);
    // The one repair that is running, with the honest counts so far. Every other repair button dims meanwhile.
    const [running, setRunning] = useState<{ id: string; progress: string } | null>(null);
    const [sheetDef, setSheetDef] = useState<RepairDef | null>(null);
    // "Do it now" actions and the re-run buttons: label of the one that is waiting for the server.
    const [pendingNow, setPendingNow] = useState<string | null>(null);

    const loadIndexStatus = async () => {
        try {
            const res = await getTools<{ indexes?: IndexStatusMap }>('/api/tools/indexes/status');
            setIndexStatus(res?.indexes ?? {});
            setIndexStatusLoaded(true);
        } catch {
            // Keep the last known status rather than clearing it on a transient failure.
        }
    };

    // Self-contained poll, not the shared gallery/search index-building
    // service: that one only fetches /api/tools/indexes/status when another
    // page has already reported a dirty index, so opening Tools on its own
    // would otherwise show nothing but the hardcoded "not built" default.
    // The phone's list of jobs reads it too, for its one-line state of Health.
    const watchIndexes = current === 'Health' || (phone && current === null);
    useEffect(() => {
        if (!watchIndexes) return undefined;
        void loadIndexStatus();
        const interval = setInterval(() => { void loadIndexStatus(); }, INDEX_STATUS_POLL_MS);
        return () => clearInterval(interval);
    }, [watchIndexes]);

    // A deep link ("Open in Workbench" from the gallery) pre-selects those
    // photos, but any photo in the loaded library can be searched for and
    // selected here too.
    useEffect(() => {
        if (workbenchFilenames.length) {
            setWbSelection(workbenchFilenames);
            setSection('Workbench');
        }
    }, [route.params.filenames]); // eslint-disable-line react-hooks/exhaustive-deps

    const reselectHistoryAction = async (actionId?: string) => {
        if (!actionId) return;
        setReselectingId(actionId);
        try {
            const res = await getTools<{ filenames?: string[] }>(`/api/tools/workbench/actions/${actionId}`);
            const filenames = Array.isArray(res?.filenames) ? res.filenames : [];
            if (!filenames.length) {
                toast("Those photos aren't available anymore", undefined, undefined, 'error');
                return;
            }
            navigate('tools', { filenames: filenames.join(',') });
        } catch {
            toast('Couldn’t reselect those photos', undefined, undefined, 'error');
        } finally {
            setReselectingId(null);
        }
    };

    const loadDiagnostic = async () => {
        setDiagnosticLoading(true);
        try {
            const res = await get<PeopleDiagnostic>('/api/people/diagnostic');
            setDiagnostic(res ?? null);
        } catch {
            setDiagnostic(null);
        } finally {
            setDiagnosticLoading(false);
        }
    };

    useEffect(() => {
        if (current !== 'Diagnostics') return;
        void loadDiagnostic();
    }, [current]);

    const loadHistory = async () => {
        setHistoryLoading(true);
        try {
            const res = await getTools<{ actions?: HistoryEntry[] }>('/api/tools/workbench/actions');
            setHistory(Array.isArray(res?.actions) ? res.actions : []);
        } catch {
            setHistory([]);
        } finally {
            setHistoryLoading(false);
        }
    };

    useEffect(() => {
        if (current !== 'History') return;
        void loadHistory();
    }, [current]);

    const toggleWbSelect = (id: string) =>
        setWbSelection((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
    const toggleIn = (setter: React.Dispatch<React.SetStateAction<string[]>>) => (name: string) =>
        setter((prev) => (prev.includes(name) ? prev.filter((s) => s !== name) : [...prev, name]));
    const toggleStep = toggleIn(setSteps);
    const toggleWbStep = toggleIn(setWbSteps);

    // Log a history row so History reflects the run even for purely in-browser
    // processing (which otherwise never touches the backend). Best-effort.
    const recordAction = (
        stepNames: string[], scope: 'selected' | 'library', filenames?: string[], action = 'reprocess',
        result?: Pick<ActionResult, 'outcome' | 'detail'>,
    ) => {
        void postTools('/api/tools/workbench/actions', {
            action,
            steps: stepNames,
            scope,
            filenameCount: filenames?.length ?? 0,
            filenames: filenames ?? [],
            force: true,
            ...(result ? { outcome: result.outcome, detail: result.detail ?? '' } : {}),
        }).catch(() => { /* logging must never block the run */ });
    };

    // Kick a model load when the run needs AI steps but the model isn't ready,
    // so ocr/vision/faces don't sit at 'pending' forever waiting for a click.
    const ensureModelForActions = (actions: BrowserProcessingAction[]) => {
        if (backendMode) return;
        if (!actions.some((a) => AI_STEPS.has(a))) return;
        if (browserAiModelState.status !== 'available') void loadBrowserAiModel();
    };

    const runWorkbench = async () => {
        const actions = wbSteps.map((s) => STEP_ACTIONS[s]).filter(Boolean);
        if (!actions.length || !wbSelection.length) return;
        ensureModelForActions(actions);
        setPendingNow('workbench');
        try {
            const queued = await startBrowserProcessing({ actions, filenames: wbSelection, force: true });
            recordAction(wbSteps, 'selected', wbSelection, 'reprocess', { outcome: 'success' });
            toast(queued > 0
                ? `Re-processing ${queued} photo${queued === 1 ? '' : 's'} · ${wbSteps.join(', ')}`
                : `Queued ${wbSelection.length} photo${wbSelection.length === 1 ? '' : 's'} · ${wbSteps.join(', ')}`);
        } catch (error) {
            const message = failureReason(error, 'Couldn’t start processing');
            recordAction(wbSteps, 'selected', wbSelection, 'reprocess', { outcome: 'failed', detail: message });
            toast(message, undefined, undefined, 'error');
        } finally {
            setPendingNow(null);
        }
    };

    const runSelected = async () => {
        const actions = steps.map((s) => STEP_ACTIONS[s]).filter(Boolean);
        if (!actions.length) return;
        if (backendMode) {
            toast('This deployment processes on the server, so there is nothing to run in the browser. Repair → Re-run everything re-runs the library on the server, except for libraries that process through upload waves.');
            return;
        }
        ensureModelForActions(actions);
        setPendingNow('library');
        try {
            const queued = await startBrowserProcessing({ actions, force: true });
            recordAction(steps, 'library', undefined, 'reprocess', { outcome: 'success' });
            toast(queued > 0
                ? `Re-processing ${queued} photo${queued === 1 ? '' : 's'} · ${steps.join(', ')}`
                : `Started ${steps.join(', ')} — pulling pending photos…`);
        } catch (error) {
            const message = failureReason(error, 'Couldn’t start processing');
            recordAction(steps, 'library', undefined, 'reprocess', { outcome: 'failed', detail: message });
            toast(message, undefined, undefined, 'error');
        } finally {
            setPendingNow(null);
        }
    };

    const runProcessPending = async () => {
        setPendingNow('process');
        try {
            const res = await postTools<{ status?: string }>('/api/tools/ipwork/release', {});
            const result = describeStatusResult(res?.status, {
                queued: 'Sent pending photos to server processing',
                waveOwned: 'This library processes photos through upload waves, so there is no pending queue to start.',
            });
            toast(result.message, undefined, undefined, result.outcome === 'failed' ? 'error' : 'info');
        } catch (error) {
            toast(failureReason(error, 'Couldn’t start server processing'), undefined, undefined, 'error');
        } finally {
            setPendingNow(null);
        }
    };

    const runFlushCluster = async () => {
        setPendingNow('cluster');
        try {
            const res = await postTools<{ status?: string }>('/api/tools/cluster/flush', {});
            const result = describeStatusResult(res?.status, { queued: 'Sent buffered faces to clustering' });
            toast(result.message, undefined, undefined, result.outcome === 'failed' ? 'error' : 'info');
        } catch (error) {
            toast(failureReason(error, 'Couldn’t start clustering'), undefined, undefined, 'error');
        } finally {
            setPendingNow(null);
        }
    };

    const handleRebuildIndex = async (kind: string) => {
        setRebuildingIndex(kind);
        try {
            await postTools(`/api/tools/indexes/rebuild/${kind}`, {});
            const title = INDEX_KINDS.find((k) => k.kind === kind)?.title.toLowerCase();
            toast(kind === 'all' ? 'Rebuilding all lists…' : `Rebuilding ${title}…`);
            await loadIndexStatus();
        } catch {
            toast(`Couldn’t rebuild ${kind === 'all' ? 'the lists' : INDEX_KINDS.find((k) => k.kind === kind)?.title.toLowerCase() ?? 'that list'}`, undefined, undefined, 'error');
        } finally {
            setRebuildingIndex(null);
        }
    };

    // Each runner walks the library in pages and reports honest counts so far through `progress`.
    const repairPersonFaceCounts = async (progress: (text: string) => void): Promise<ActionResult> => {
        let fixed = 0;
        let moved = 0;
        try {
            let after = '';
            for (;;) {
                const slice = await postTools<{ complete: boolean; lastChecked: string; repaired: unknown[]; overflow: { missing: number }[] }>(
                    '/api/tools/people/reconcile-faces', { apply: true, after });
                fixed += slice.repaired.length;
                moved += slice.overflow.reduce((sum, entry) => sum + entry.missing, 0);
                progress(`${fixed} ${fixed === 1 ? 'person' : 'people'} repaired so far.`);
                if (slice.complete) break;
                after = slice.lastChecked;
            }
            const parts = [
                fixed ? `repaired ${fixed} ${fixed === 1 ? 'person' : 'people'}` : '',
                moved ? `moved ${moved} faces to overflow rows of people whose list was full` : '',
            ].filter(Boolean);
            const message = parts.length ? parts.join(', ').replace(/^./, (c) => c.toUpperCase()) : 'Every person’s face list is already correct';
            return { outcome: 'success', message, detail: message };
        } catch {
            const message = fixed || moved ? `Repaired ${fixed} ${fixed === 1 ? 'person' : 'people'}, then stopped. Run it again.` : 'Couldn’t repair person face counts';
            return { outcome: fixed || moved ? 'partial' : 'failed', message, detail: message };
        }
    };

    const attachLiveClips = async (progress: (text: string) => void): Promise<ActionResult> => {
        let clips = 0;
        let attached = 0;
        let newlyAttached = 0;
        try {
            let after = '';
            for (;;) {
                const slice = await postTools<{ complete: boolean; lastChecked: string; clips: number; attached: number; newlyAttached: number }>(
                    '/api/tools/live-photos/attach', { after });
                clips += slice.clips;
                attached += slice.attached;
                newlyAttached += slice.newlyAttached;
                progress(`${newlyAttached} attached · ${clips} clips found so far.`);
                if (slice.complete) break;
                after = slice.lastChecked;
            }
            const message = clips
                ? `Attached ${newlyAttached} Live Photo clip${newlyAttached === 1 ? '' : 's'} (${attached} of ${clips} now play from their photo)`
                : 'No Live Photo clips found';
            return { outcome: 'success', message, detail: message };
        } catch {
            const message = newlyAttached ? `Attached ${newlyAttached}, then stopped. Run it again.` : 'Couldn’t attach Live Photo clips';
            return { outcome: newlyAttached ? 'partial' : 'failed', message, detail: message };
        }
    };

    const executeRepair = async (def: RepairDef) => {
        setRunning({ id: def.id, progress: 'Starting…' });
        const progress = (text: string) => setRunning({ id: def.id, progress: text });
        const errorReason = (error: unknown) => failureReason(error, `Couldn’t start ${def.title.toLowerCase()}`);
        let result: ActionResult;
        try {
            if (def.id === 'face-counts') result = await repairPersonFaceCounts(progress);
            else if (def.id === 'live-clips') result = await attachLiveClips(progress);
            else if (def.admin?.path === BACKFILL_PATH) {
                result = await runBackfillBatches(
                    (batchBody) => postAdmin<BackfillBatch>(BACKFILL_PATH, batchBody),
                    (totals) => progress(`${totals.queued} queued · ${totals.skipped} skipped · ${totals.failed} failed so far. This cannot be stopped once started.`),
                    errorReason,
                );
            } else if (def.admin) {
                result = describeQueueResult(def.queuedName, await postAdmin<QueueResponse>(def.admin.path, def.admin.body));
            } else return;
        } catch (error) {
            result = { outcome: 'failed', message: errorReason(error), detail: errorReason(error) };
        }
        // Recorded for failures too, so History shows what happened and not just that it was clicked.
        recordAction([def.title], 'library', undefined, def.title, result);
        toast(result.message, undefined, undefined, result.outcome === 'success' ? 'info' : 'error');
        setRunning(null);
    };

    // A desktop asks in a dialog, a phone in a bottom sheet; both say what, how many, how long and that it cannot be stopped.
    const requestRepair = async (def: RepairDef) => {
        if (running) return;
        if (phone) { setSheetDef(def); return; }
        const copy = confirmCopy(def, totalPhotos, libraryName);
        const confirmed = await confirmDialog({ ...copy, danger: def.danger });
        if (confirmed) await executeRepair(def);
    };

    const confirmSheet = () => {
        const def = sheetDef;
        setSheetDef(null);
        if (def) void executeRepair(def);
    };

    const runVerifyFaceIndex = async () => {
        const filenames = verifyInput.split(/[\n,]/).map((f) => f.trim()).filter(Boolean);
        if (!filenames.length) return;
        setVerifyLoading(true);
        setVerifyResult(null);
        try {
            const result = await postAdmin<VerifyFaceIndexResult>('/api/admin/people/verify-face-index', { filenames });
            setVerifyResult(result);
            toast(result.mismatches > 0
                ? `Fixed ${result.mismatches} of ${result.checked} photo${result.checked === 1 ? '' : 's'}`
                : `All ${result.checked} photo${result.checked === 1 ? '' : 's'} already correct`);
        } catch {
            toast('Couldn’t check those photos', undefined, undefined, 'error');
        } finally {
            setVerifyLoading(false);
        }
    };

    // ---- Health ----
    const idlePill: Pill = { tone: 'mut', text: 'Idle' };
    const runPill = (label: string | undefined): Pill => ({ tone: 'run', text: label || 'Running' });
    const indexPills = INDEX_KINDS.map((k) => ({ ...k, pill: indexPill(indexStatus[k.kind], indexStatusLoaded, rebuildingIndex === k.kind || rebuildingIndex === 'all') }));
    const outOfDate = indexPills.filter((k) => indexNeedsAttention(k.pill)).length;

    const healthSummary = (): string => {
        const parts = [
            ipworkActive ? 'Server processing is running' : clusteringActive ? 'Grouping faces' : browserProcessingActive ? 'Processing in this browser' : '',
            !indexStatusLoaded ? '' : outOfDate ? `${outOfDate} ${outOfDate === 1 ? 'list' : 'lists'} out of date` : '',
        ].filter(Boolean);
        return parts.length ? parts.join(' · ') : indexStatusLoaded ? 'Everything is ready' : 'Checking…';
    };

    const rowStatic = (title: string, note: string | undefined, pill: Pill, action?: React.ReactNode) => (
        <div className="tl-row" key={title}>
            <div className="tl-text"><b>{title}</b>{note ? <span>{note}</span> : null}</div>
            <PillView pill={pill} />{action}
        </div>
    );

    const doNowRow = (key: string, title: string, note: string, label: string, pending: string, onClick: () => void, busy: boolean) => (
        <div className="tl-row" key={key}>
            <div className="tl-text"><b>{title}</b><span>{note}</span></div>
            <button type="button" className="btn btn-sm" disabled={busy} aria-busy={busy || undefined} onClick={onClick}>{busy ? pending : label}</button>
        </div>
    );

    const stepChips = (names: string[], toggle: (name: string) => void) => (
        <div className="tl-chips">
            {Object.keys(STEP_ACTIONS).map((name) => (
                <button key={name} type="button" className={`tl-chip${names.includes(name) ? ' on' : ''}`} aria-pressed={names.includes(name)} onClick={() => toggle(name)}>{name}</button>
            ))}
        </div>
    );

    const health = (
        <div className="tl-cols">
            <div>
                <Group title="What is running">
                    <div className="tl">
                        {rowStatic('Grouping faces into people', 'Starts by itself 5 minutes after faces are found', clusteringActive ? runPill(clusteringStatusLabel) : idlePill)}
                        {rowStatic('Server processing', 'Makes thumbnails, tags and places after an upload', ipworkActive ? runPill(ipworkStatusLabel) : idlePill)}
                        {rowStatic('Processing in this browser', 'Only used when the server is not doing it', browserProcessingActive ? runPill('Running') : idlePill)}
                        {rowStatic('Background jobs', undefined, activeJobs.length ? runPill(`${activeJobs.length} active`) : idlePill)}
                    </div>
                    {activeJobs.length > 0 && (
                        <div className="tl tl-jobs">
                            {activeJobs.slice(0, 12).map((job) => (
                                <div key={job.jobId} className="tl-row"><div className="tl-text"><b>{job.title || job.kind}</b><span>{[job.status, job.message].filter(Boolean).join(' · ')}</span></div></div>
                            ))}
                        </div>
                    )}
                </Group>
                <Group title="Lists and search" note="Rebuild one if photos are missing from it">
                    <div className="tl">
                        {indexPills.map((k) => rowStatic(
                            k.title, k.note, k.pill,
                            indexNeedsAttention(k.pill) && !phone ? (
                                <button type="button" className="btn btn-sm" disabled={rebuildingIndex !== null} onClick={() => void handleRebuildIndex(k.kind)}>Rebuild</button>
                            ) : null,
                        ))}
                    </div>
                    {phone && outOfDate > 0 && <p className="tl-hint">Tap Rebuild all lists below to bring them up to date.</p>}
                </Group>
            </div>
            <div>
                <Group title="Do it now">
                    <div className="tl">
                        {doNowRow('process', 'Process waiting photos', 'Starts by itself after an upload. Use this if photos are still waiting.', 'Process now', 'Sending…', () => void runProcessPending(), pendingNow === 'process')}
                        {doNowRow('cluster', 'Group faces now', 'Normally waits until faces go quiet for 5 minutes.', 'Group now', 'Sending…', () => void runFlushCluster(), pendingNow === 'cluster')}
                        {doNowRow('all', 'Rebuild all lists', 'Photo order, search, albums and people.', 'Rebuild all', 'Rebuilding…', () => void handleRebuildIndex('all'), rebuildingIndex === 'all')}
                    </div>
                </Group>
                <Group title="Re-run on the whole library">
                    <div className="tl-card">
                        <p className="tl-lbl">Pick the steps to run again.</p>
                        {stepChips(steps, toggleStep)}
                        <button type="button" className="btn btn-primary tl-wide" onClick={() => void runSelected()} disabled={!steps.length || browserProcessingActive || pendingNow === 'library'} aria-busy={pendingNow === 'library' || undefined}>
                            {pendingNow === 'library' ? 'Starting…' : `Run ${steps.length} ${steps.length === 1 ? 'step' : 'steps'} on the whole library`}
                        </button>
                    </div>
                </Group>
            </div>
        </div>
    );

    // ---- Workbench ----
    const wbReady = wbSteps.length > 0 && wbSelection.length > 0;
    const workbench = (
        <>
            <p className="tl-lbl">
                Search or sort your library, tick the photos you want, then re-run any step on them. Each tile shows how the steps did and
                an <InfoGlyph className="pt-inline-icon" /> for its date, camera and tags.
            </p>
            <WorkbenchGrid pinned={workbenchFilenames} selection={wbSelection} onToggleSelect={toggleWbSelect} onSelectMany={setWbSelection} />
            <div className="tl-bar">
                <b>{wbSelection.length} selected</b>
                {stepChips(wbSteps, toggleWbStep)}
                <span className="tl-grow" />
                {wbSelection.length > 0 && <button type="button" className="tl-link" onClick={() => setWbSelection([])}>Clear</button>}
                <button type="button" className="btn btn-primary" disabled={!wbReady || browserProcessingActive || pendingNow === 'workbench'} aria-busy={pendingNow === 'workbench' || undefined} onClick={() => void runWorkbench()}>
                    {pendingNow === 'workbench' ? 'Starting…' : `Re-run ${wbSteps.length} ${wbSteps.length === 1 ? 'step' : 'steps'} on ${wbSelection.length} ${wbSelection.length === 1 ? 'photo' : 'photos'}`}
                </button>
            </div>
        </>
    );

    // ---- Repair ----
    const repairRow = (def: RepairDef) => {
        const isRunning = running?.id === def.id;
        const dimmed = running !== null && !isRunning;
        const stuck = def.id === 'stuck-uploads';
        const body = (
            <>
                <div className="tl-text"><b>{def.title}</b><span>{def.desc}</span></div>
                {isRunning
                    ? <PillView pill={{ tone: 'run', text: 'Running' }} />
                    : stuck ? null
                        : phone ? <ChevGlyph className="tl-chev" aria-hidden="true" />
                            : <button type="button" className={`btn btn-sm${def.danger ? ' btn-danger' : ''}`} disabled={running !== null} onClick={() => void requestRepair(def)}>{def.button}</button>}
                {isRunning && (
                    <div className="tl-progress" role="status">
                        <div className="up-prog ind"><i /></div>
                        <p className="tl-lbl">{running.progress}</p>
                    </div>
                )}
                {stuck && (
                    // A disabled fieldset dims and disables every button inside while another repair runs.
                    <fieldset className="tl-embed" disabled={running !== null}>
                        <StuckWavesCard onMessage={(message, error) => toast(message, undefined, undefined, error ? 'error' : undefined)} />
                    </fieldset>
                )}
            </>
        );
        const cls = `tl-row${isRunning ? ' busy' : ''}${dimmed ? ' dim' : ''}`;
        return phone && !stuck
            ? <button key={def.id} type="button" className={`${cls} tl-tap`} disabled={running !== null} onClick={() => void requestRepair(def)}>{body}</button>
            : <div key={def.id} className={cls}>{body}</div>;
    };

    const verifyCard = (
        <div className="tl-card">
            <p className="tl-lbl">Type file names, one per line or separated by commas, to re-check their faces. Wrong ones are fixed, the rest are confirmed.</p>
            <textarea
                className="pt-verify-input"
                rows={3}
                placeholder={'IMG_1234.jpg\nIMG_1235.heic'}
                value={verifyInput}
                onChange={(e) => setVerifyInput(e.target.value)}
                disabled={verifyLoading}
            />
            <div className="tl-verify-actions">
                <button type="button" className="btn btn-sm" disabled={verifyLoading || running !== null || !verifyInput.trim()} onClick={() => void runVerifyFaceIndex()}>
                    {verifyLoading ? <Spinner label="Checking…" center={false} /> : 'Check and repair'}
                </button>
                {verifyResult && (
                    <span className="tl-lbl">Last check: {verifyResult.checked} checked · <b>{verifyResult.mismatches} fixed</b> · {verifyResult.errors} error{verifyResult.errors === 1 ? '' : 's'}</span>
                )}
            </div>
            {verifyResult && verifyResult.results.length > 0 && (
                <div className="pt-verify-results">
                    {verifyResult.results.map((r) => (
                        <div key={r.filename} className={`pt-verify-row${r.mismatch ? ' fixed' : ''}${r.error ? ' error' : ''}`}>
                            {r.filename}
                            {r.error
                                ? ` — error: ${r.error}`
                                : r.mismatch
                                    ? ` — was ${(r.beforeFaceIds ?? []).length}, now ${(r.afterFaceIds ?? []).length} face(s)`
                                    : ` — OK (${(r.afterFaceIds ?? []).length} face(s))`}
                        </div>
                    ))}
                </div>
            )}
        </div>
    );

    const repair = (
        <>
            <p className="tl-note">These fixes run across the whole library and can take a while. Only one runs at a time. Starting one shows its progress here and in the activity stack, and the result is saved in History.</p>
            {REPAIR_GROUPS.map((group) => (
                <Group key={group} title={group} danger={group === 'Clean-up'}>
                    {group === 'Check specific photos' ? verifyCard : <div className="tl">{REPAIRS.filter((d) => d.group === group).map(repairRow)}</div>}
                </Group>
            ))}
        </>
    );

    // ---- History ----
    const historyView = historyLoading ? (
        <Spinner label="Loading history…" center={false} />
    ) : (
        <>
            <p className="tl-lbl">The last actions, newest first. Re-runs on chosen photos can select the same photos again.</p>
            <div className="tl">
                {history.length === 0 && <div className="tl-row"><div className="tl-text"><span>No recent actions.</span></div></div>}
                {history.map((h, i) => {
                    const row = describeHistoryEntry(h);
                    // On a phone the state is written in the title so it does not depend on colour.
                    const title = phone && row.pill && row.pill.text !== 'Done' ? `${row.title} · ${row.pill.text.toLowerCase()}` : row.title;
                    return (
                        <div key={h.actionId ?? i} className="tl-row">
                            <div className="tl-text"><b>{title}</b><span>{row.sub}</span></div>
                            {!phone && row.pill && <PillView pill={row.pill} />}
                            {h.actionId && (h.filenameCount ?? 0) > 0 && (
                                <button
                                    type="button"
                                    className="pt-history-reselect"
                                    title="Reselect these photos"
                                    aria-label="Reselect these photos"
                                    disabled={reselectingId === h.actionId}
                                    onClick={() => void reselectHistoryAction(h.actionId)}
                                >
                                    <ArrowsPointingOutIcon />
                                </button>
                            )}
                        </div>
                    );
                })}
            </div>
        </>
    );

    // ---- Diagnostics ----
    const stat = (value: number, label: string, bad = false) => (
        <div className={`tl-stat${bad && value > 0 ? ' bad' : ''}`} key={label}><b>{value.toLocaleString('en')}</b><span>{label}</span></div>
    );
    const yesNoPill = (yes: boolean, yesText = 'Yes', noText = 'No'): Pill => (yes ? { tone: 'ok', text: yesText } : { tone: 'mut', text: noText });
    const diagnostics = (
        <>
            {diagnosticLoading && !diagnostic && <Spinner label="Running diagnostics…" center={false} />}
            {!diagnosticLoading && !diagnostic && <p className="tl-note">Couldn’t load diagnostics.</p>}
            {diagnostic && (
                <>
                    {diagnostic.recommendation && <p className="tl-note"><InfoGlyph aria-hidden="true" /><span>{diagnostic.recommendation}</span></p>}
                    <Group title="Faces">
                        <div className="tl-stats">
                            {stat(diagnostic.totalFaces, 'Faces found')}
                            {stat(diagnostic.acceptedForClustering, 'Accepted for grouping')}
                            {stat(diagnostic.unassignedFaces, 'Waiting to be grouped', true)}
                            {stat(diagnostic.confirmedFaces, 'You confirmed')}
                            {stat(diagnostic.totalPeople, 'People')}
                            {stat(diagnostic.rejectedFaces, 'Rejected')}
                            {stat(diagnostic.suspiciousFaces, 'Probably not faces')}
                            {stat(diagnostic.staleEmbeddingVersionFaces, 'Out-of-date fingerprint')}
                            {stat(diagnostic.noEmbeddingFaces, 'No fingerprint', true)}
                        </div>
                    </Group>
                    <Group title="How grouping is set up">
                        <div className="tl">
                            {rowStatic('Grouping queue', undefined, diagnostic.clusteringConfiguration.clusteringQueueAvailable ? { tone: 'ok', text: 'Available' } : { tone: 'bad', text: 'Unavailable' })}
                            {rowStatic('Processing in this browser only', diagnostic.clusteringConfiguration.browserOnlyProcessing ? undefined : 'No: the server does the work', yesNoPill(diagnostic.clusteringConfiguration.browserOnlyProcessing))}
                            {rowStatic('Grouping job running', undefined, yesNoPill(!!diagnostic.clusteringConfiguration.activeClusteringJob))}
                        </div>
                    </Group>
                </>
            )}
        </>
    );

    const sectionLine: Record<ToolsSection, string> = {
        Health: healthSummary(),
        Workbench: 'Re-run steps on photos you pick',
        Repair: 'Library-wide fixes',
        History: history.length ? `Last: ${describeHistoryEntry(history[0]).sub.split(' · ').find((p) => /^(Today|Yesterday|\d)/.test(p)) ?? 'see what was run'}` : 'What was run, and how it went',
        Diagnostics: 'Why faces are not grouping',
    };
    const views: Record<ToolsSection, React.ReactNode> = {
        Health: health, Workbench: workbench, Repair: repair, History: historyView, Diagnostics: diagnostics,
    };
    const runningDef = running ? REPAIRS.find((d) => d.id === running.id) : undefined;
    const sheetCopy = sheetDef ? confirmCopy(sheetDef, totalPhotos, libraryName) : null;

    return (
        <div className={`tl-page${phone ? ' phone' : ''}`}>
            {phone && current !== null ? (
                <>
                    <button type="button" className="pt-back" onClick={() => setSection(null)}><ChevronLeft aria-hidden="true" />Tools</button>
                    <h1 className="pt-page-title">{current}</h1>
                </>
            ) : (
                <div className="pt-toolbar">
                    <div>
                        <h1 className="pt-page-title">Tools</h1>
                        <p className="pt-page-sub">Keep your library healthy</p>
                    </div>
                </div>
            )}

            {!phone && (
                <div className="pt-subnav" role="tablist" aria-label="Tools">
                    {TOOLS_SECTIONS.map((t) => (
                        <button key={t} type="button" role="tab" aria-selected={current === t} className={`pt-subnav-item${current === t ? ' on' : ''}`} onClick={() => setSection(t)}>{t}</button>
                    ))}
                </div>
            )}

            {phone && current === null ? (
                <>
                    <div className="tl" role="list">
                        {TOOLS_SECTIONS.map((t) => (
                            <button key={t} type="button" role="listitem" className="tl-row tl-tap" onClick={() => setSection(t)}>
                                <div className="tl-text"><b>{t}</b><span>{sectionLine[t]}</span></div>
                                <ChevGlyph className="tl-chev" aria-hidden="true" />
                            </button>
                        ))}
                    </div>
                    <p className="tl-note"><InfoGlyph aria-hidden="true" /><span>Tools is for looking after the library. Everyday browsing never needs it.</span></p>
                </>
            ) : current && views[current]}

            {running && runningDef && (
                <StackWidget id="tools-repair">
                    <div className="up-dock up-bar" role="region" aria-label={`${runningDef.title} running`}>
                        <div className="up-t"><b>{runningDef.title}</b><span>{running.progress}</span></div>
                        <div className="up-prog ind"><i /></div>
                    </div>
                </StackWidget>
            )}

            <BottomSheet open={!!sheetDef} onClose={() => setSheetDef(null)} title={sheetCopy?.title}>
                {sheetCopy && (
                    <div className="tl-sheet">
                        <p>{sheetCopy.message}</p>
                        <button type="button" className={`btn tl-wide ${sheetDef?.danger ? 'btn-danger' : 'btn-primary'}`} onClick={confirmSheet}>{sheetCopy.confirmLabel}</button>
                        <button type="button" className="btn tl-wide" onClick={() => setSheetDef(null)}>Cancel</button>
                    </div>
                )}
            </BottomSheet>
        </div>
    );
};

export default ToolsPage;
