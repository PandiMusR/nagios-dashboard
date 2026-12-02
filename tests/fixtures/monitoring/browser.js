function requireMonitoring(condition, message) {
    if (!condition) throw new Error(message);
}

async function waitForMonitoring(predicate) {
    for (let attempt = 0; attempt < 180; attempt++) {
        if (predicate()) return;
        await new Promise(resolve => setTimeout(resolve, 25));
    }
    throw new Error('Timed out waiting for monitoring UI');
}

async function verifyMonitoringTable() {
    const tbody = document.getElementById('hosts_table');
    const search = document.getElementById('filter_search');
    const range = document.getElementById('page_range');
    const size = document.getElementById('page_size');
    const rowCount = () => tbody.querySelectorAll('.host-row').length;
    const firstHost = () => tbody.rows[0]?.querySelector('.host-checkbox')?.dataset.host;
    await waitForMonitoring(() => previousAlarms?.size === 8500 && alarmRequest === null);
    const deliveredFetch = window.fetch;
    let revisionConflicts = 0;
    try {
        window.fetch = (url, options) => {
            if (String(url).includes('/alarm-state?') && String(url).includes('offset=1000') && !revisionConflicts) {
                revisionConflicts++;
                return Promise.resolve(new Response('{}', {status: 409}));
            }
            return deliveredFetch(url, options);
        };
        previousAlarms = null;
        alarmRevision = '';
        await pollAlarmState();
        requireMonitoring(revisionConflicts === 1 && previousAlarms?.size === 8500 &&
            !document.querySelector('#notificationToast .notification-item'),
        'Cold alarm state did not retry a revision change without emitting mixed notifications');
    } finally {
        window.fetch = deliveredFetch;
    }
    requireMonitoring(range.textContent === '1–50 of 8500' && rowCount() === 50, 'First page or aggregate is incorrect');

    const firstRow = tbody.rows[0];
    firstRow.querySelector('.host-checkbox').click();
    await loadMonitoringData();
    requireMonitoring(tbody.rows[0] === firstRow && firstRow.querySelector('.host-checkbox').checked,
        'Refreshing lost an unchanged row or its selection');

    document.getElementById('page_next').click();
    await waitForMonitoring(() => range.textContent === '51–100 of 8500');
    await loadMonitoringData();
    requireMonitoring(range.textContent === '51–100 of 8500' && rowCount() === 50, 'Refresh reset the active page');
    size.value = '100';
    size.dispatchEvent(new Event('change'));
    await waitForMonitoring(() => rowCount() === 100 && range.textContent === '1–100 of 8500');
    size.value = '25';
    size.dispatchEvent(new Event('change'));
    await waitForMonitoring(() => rowCount() === 25 && range.textContent === '1–25 of 8500');
    pages.table = 999999;
    await loadMonitoringData();
    requireMonitoring(range.textContent === '8476–8500 of 8500' &&
        document.getElementById('page_next').disabled, 'Out-of-range page did not recover');

    search.value = 'fixture-host-09998';
    search.dispatchEvent(new Event('input', {bubbles: true}));
    await waitForMonitoring(() => rowCount() === 1 && firstHost() === 'fixture-host-09998');
    requireMonitoring(document.getElementById('total_down').textContent === '8500', 'Search reduced the global count');

    const originalFetch = window.fetch;
    let release;
    const delayed = new Promise(resolve => { release = resolve; });
    let captured = false;
    let reorderingRequest;
    try {
        window.fetch = async (url, options) => {
            if (String(url).includes('keyword=fixture-host-09997')) {
                const response = await originalFetch(url, {...options, signal: null});
                captured = true;
                await delayed;
                return response;
            }
            return originalFetch(url, options);
        };
        search.value = 'fixture-host-09997';
        reorderingRequest = loadMonitoringData();
        await waitForMonitoring(() => captured);
        search.value = 'fixture-host-09999';
        await loadMonitoringData();
        release();
        await reorderingRequest;
        requireMonitoring(rowCount() === 1 && firstHost() === 'fixture-host-09999', 'Stale response replaced newer results');
    } finally {
        release();
        window.fetch = originalFetch;
    }

    const previous = tbody.rows[0];
    try {
        window.fetch = (url, options) => String(url).includes('/data?') ?
            Promise.resolve(new Response('{}', {status: 503})) : originalFetch(url, options);
        await loadMonitoringData();
        requireMonitoring(tbody.rows[0] === previous &&
            document.getElementById('monitoring_load_state').textContent.includes('last loaded page'),
        'Failed refresh did not retain the previous rows');
    } finally {
        window.fetch = originalFetch;
    }

    search.value = '';
    applyFilters();
    await waitForMonitoring(() => rowCount() === 25 && range.textContent === '1–25 of 8500');
    sortTable('host_name');
    sortTable('host_name');
    await waitForMonitoring(() => firstHost() === 'fixture-host-09999');
    const csvResponse = await fetch(monitoringBase + '/export-csv?' + monitoringQuery('table'));
    const csv = await csvResponse.text();
    requireMonitoring(csvResponse.ok && csv.trimEnd().split('\n').length === 8501, 'CSV export omitted off-page records');

    tbody.rows[0].querySelector('.btn-stage').click();
    await waitForMonitoring(() => document.getElementById('stageModal').classList.contains('show'));
    document.querySelector('#stage-options-list input[value=cs]').closest('label').click();
    document.getElementById('stage_comment').value = 'browser fixture verification';
    document.getElementById('submitStageBtn').click();
    await waitForMonitoring(() => tbody.rows[0]?.textContent.includes('browser fixture verification'));
    return ['cold alarm revision retry', 'pagination', 'page size', 'clamping', 'search', 'sort', 'preserved selection',
        'stale response rejection', 'failed refresh retention', 'complete CSV', 'stage action'];
}

async function verifyMonitoringAlarmsAndWall() {
    const search = document.getElementById('filter_search');
    search.value = 'fixture-host-09999';
    applyFilters();
    await waitForMonitoring(() => document.getElementById('filtered_count').textContent === '1');
    await waitForMonitoring(() => alarmRequest === null);
    await pollAlarmState();
    const toasts = Array.from(document.querySelectorAll('#notificationToast .notification-item'), item => item.textContent);
    requireMonitoring(toasts.some(text => text.includes('fixture-host-09990') && text.includes('DOWN')), 'Off-page DOWN alarm missing');
    requireMonitoring(toasts.some(text => text.includes('fixture-host-09998') && text.includes('UP')), 'Off-page UP alarm missing');
    requireMonitoring(document.getElementById('filtered_count').textContent === '1', 'Alarm refresh affected table search');

    toggleViewOnly();
    await waitForMonitoring(() => document.querySelectorAll('#view-only-tbody tr[data-key]').length === 25);
    const down = Number(document.getElementById('wall_down_count').textContent);
    const unreachable = Number(document.getElementById('wall_unreach_count').textContent);
    requireMonitoring(down + unreachable === 8499, 'Wall counts were limited to its current page');
    document.getElementById('wall_page_next').click();
    await waitForMonitoring(() => document.getElementById('wall_page_range').textContent === '26–50 of 8499');
    return ['off-page DOWN and UP alarms', 'wall aggregate counts', 'wall pagination'];
}
