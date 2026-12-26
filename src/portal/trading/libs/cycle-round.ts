
export function cycleT(cycle: any): number | null {
    const raw = cycle ? cycle.t_value : null;
    if (raw === null || raw === undefined || raw === '') return null;
    const t = Number(raw);
    return Number.isFinite(t) && t > 0 ? t : null;
}

export function formatT(t: number): string {
    return String(Math.round(t * 100) / 100);
}

function divisionOf(cycle: any): number {
    const n = Number(cycle ? cycle.division_count : 0);
    return Number.isFinite(n) && n > 0 ? n : 0;
}

// "T 15.9 / 20" — or "회차 15 / 20" (roundWord) when the cycle has no FireGate T.
export function roundLabel(cycle: any, roundWord: string = ''): string {
    const t = cycleT(cycle);
    const division = divisionOf(cycle);
    if (t !== null) return `T ${formatT(t)} / ${division}`;
    const current = Number(cycle ? cycle.current_round : 0) || 0;
    return `${roundWord ? roundWord + ' ' : ''}${current} / ${division}`;
}

export function roundProgress(cycle: any): number {
    const division = divisionOf(cycle);
    if (division <= 0) return 0;
    const t = cycleT(cycle);
    const value = t !== null ? t : (Number(cycle ? cycle.current_round : 0) || 0);
    return Math.max(0, Math.min(100, Math.round(value / division * 100)));
}

// FireGate reverse mode, as far as the screen can tell without asking FireGate:
// FireGate's exhausted rule (T > splits - 1), under which the reservations
// follow FireGate's reverse guide (firegate_bridge.is_exhausted_v4). The pages
// do not load FireGate's reverseState, so a reverse portfolio whose T has
// already dropped below that (reverse sells multiply T by 0.9) shows nothing.
export function reverseLabel(cycle: any): string {
    const t = cycleT(cycle);
    const division = divisionOf(cycle);
    if (t !== null && division > 0 && t > division - 1) return '소진 · 리버스 기준';
    return '';
}
