import React, { useEffect, useMemo, useSyncExternalStore } from 'react';
import { AlertGlyph, CheckGlyph, CloseGlyph } from './RedesignIcons';
import { IconButton } from '../../../components/ui/Button';
import { StackWidget } from './WidgetStack';
import {
    dismissJob, dismissSettledJobs, getJobsSnapshot, isSettled, jobsInScope, startJobTracker, subscribeJobs, type TrackedJob,
} from '../../../services/jobTracker';

// The Activity card for queued jobs. One card in the shared stack lists every job this browser follows
// for the active library. A job stays until the person dismisses it, so a result is never missed.

const SHOWN = 3;

const isBad = (job: TrackedJob): boolean => job.view?.status === 'failed' || job.view?.status === 'partial';

const heading = (job: TrackedJob): string => {
    const view = job.view;
    if (view && isSettled(view.status)) return view.title || job.label;
    // A queued job's activeText is only "Queued". The label names the work; the line under it says what is ahead.
    if (view?.status === 'queued') return job.label && job.label !== view.activeText ? job.label : 'Queued';
    return view?.activeText || job.label;
};

const detail = (job: TrackedJob): string => {
    const view = job.view;
    if (!view) return 'Queued. Waiting for other work.';
    if (isSettled(view.status)) return view.message || '';
    return view.status === 'queued' ? (view.waitingText || 'Queued. Waiting for other work.') : '';
};

const JobRow: React.FC<{ job: TrackedJob }> = ({ job }) => {
    const view = job.view;
    const settled = Boolean(job.settledAt);
    const bad = isBad(job);
    const pct = !settled && typeof view?.percent === 'number' ? view.percent : null;
    const sub = detail(job);
    return (
        <li className="jd-job">
            <div className="pd-row">
                <span className="up-head">
                    <span className={`up-ico${bad ? ' bad' : ''}`}>
                        {bad ? <AlertGlyph aria-hidden="true" /> : settled ? <CheckGlyph aria-hidden="true" /> : <span className="pd-spin" aria-hidden="true" />}
                    </span>
                    <span className="up-t"><b>{heading(job)}</b>{sub ? <span>{sub}</span> : null}</span>
                </span>
                {settled ? <IconButton label="Dismiss" variant="link" size="sm" onClick={() => dismissJob(job.jobId)}><CloseGlyph aria-hidden="true" /></IconButton> : null}
            </div>
            {pct !== null ? (
                <div className="pd-seg" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={pct} aria-label={`${heading(job)} progress`}>
                    <i className="now"><b style={{ width: `${pct}%` }} /></i>
                </div>
            ) : null}
        </li>
    );
};

const JobDock: React.FC = () => {
    useEffect(() => startJobTracker(), []);
    const all = useSyncExternalStore(subscribeJobs, getJobsSnapshot, getJobsSnapshot);
    const jobs = useMemo(() => jobsInScope(all), [all]);
    if (!jobs.length) return null;
    const finished = jobs.every((job) => job.settledAt);
    const hidden = jobs.length - SHOWN;
    return (
        <StackWidget id="jobs" finished={finished} onDismiss={dismissSettledJobs} title={jobs.length === 1 ? 'Activity' : `${jobs.length} activities`}>
            <div className="up-dock up-bar pd-bar" role="region" aria-label="Activity">
                <ul className="jd-list">
                    {jobs.slice(0, SHOWN).map((job) => <JobRow key={job.jobId} job={job} />)}
                </ul>
                {hidden > 0 ? <span className="pd-more">{hidden} more {hidden === 1 ? 'activity' : 'activities'}</span> : null}
            </div>
        </StackWidget>
    );
};

export default JobDock;
