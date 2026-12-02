(() => {
    'use strict';

    const root = document.getElementById('topology');
    const control = name => document.getElementById('topology-' + name);
    const canvas = control('canvas');
    const edit = control('edit');
    const dialog = control('confirm');
    const style = () => getComputedStyle(root);
    const palette = () => {
        const declaration = style();
        return Object.fromEntries(['surface', 'text', 'muted', 'accent', 'up', 'down', 'unreachable', 'pending', 'unknown']
            .map(name => [name, declaration.getPropertyValue('--topo-' + name).trim()]));
    };
    let graph;
    let network;
    let nodeData;
    let edgeData;
    let hosts = new Map();
    let children = new Map();
    let original = new Map();
    let draft = new Map();
    let undo = [];
    let redo = [];
    let changed = new Set();
    let snapshot = {hosts: {}, stale: true};
    let selected = null;
    let horizontal = false;
    let editing = false;
    let saving = false;
    let conflicted = false;
    let focusMode = true;
    let generation = 0;
    let collapsed = new Set();
    let hidden = new Set();
    let branchStatus = new Map();
    const moved = new Map();
    const smallGraphLimit = 50;
    const mediumGraphLimit = 150;
    const largeBranchLimit = 8;
    const mediumBranchLimit = 16;
    const mediumSubtreeLimit = 4;
    const columnGap = 210;
    const rowGap = 92;
    const compactRowGap = 60;

    function columns(leftToRight, gap) {
        const span = leftToRight ? (canvas.clientHeight || 640) : (canvas.clientWidth || 960);
        return Math.max(2, Math.min(6, Math.floor((span - 48) / gap)));
    }

    const message = text => { control('message').textContent = text; };

    async function json(url, options) {
        const response = await fetch(url, {...options, cache: 'no-store'});
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            throw Object.assign(new Error(data.error || 'The dashboard could not complete this request.'), {
                status: response.status
            });
        }
        return data;
    }

    function hostStatus(name) {
        return Object.hasOwn(snapshot.hosts, name) ? snapshot.hosts[name] : 'UNKNOWN';
    }

    function nodeAppearance(name, colors) {
        const status = hostStatus(name);
        const branch = branchStatus.get(name);
        const problem = status === 'DOWN' || branch?.down ? 'down'
            : status === 'UNREACHABLE' || branch?.unreachable ? 'unreachable' : null;
        const state = colors[problem || status.toLowerCase()] || colors.unknown;
        const related = !focusMode || selected === null || selected === name
            || (draft.get(name) || []).includes(selected)
            || (draft.get(selected) || []).includes(name);
        return {
            opacity: related || problem ? 1 : 0.16,
            color: {
                background: colors.surface, border: state,
                highlight: {background: colors.surface, border: problem ? state : colors.accent},
                hover: {background: colors.surface, border: problem ? state : colors.accent}
            },
            font: {color: related || problem ? colors.text : colors.muted, size: 14, face: 'Inter, sans-serif'}
        };
    }

    function branchDescription(branch) {
        const childrenLabel = branch.direct === 1 ? 'direct child' : 'direct children';
        const hostsLabel = branch.total === 1 ? 'host' : 'hosts';
        return `${branch.direct} ${childrenLabel} · ${branch.total} ${hostsLabel} hidden · ${branch.down} DOWN · ${branch.unreachable} UNREACHABLE`;
    }

    function nodeText(node) {
        const branch = branchStatus.get(node.id);
        const caption = branch ? [`+${branch.total} hidden`, branch.down ? `↓ ${branch.down}` : '',
            branch.unreachable ? `! ${branch.unreachable}` : ''].filter(Boolean).join(' · ') : '';
        const title = document.createElement('div');
        title.className = 'topology-node-tooltip';
        title.textContent = [node.id, node.label !== node.id ? node.label : '', node.address,
            branch ? branchDescription(branch) : ''].filter(Boolean).join('\n');
        return {label: caption ? node.id + '\n' + caption : node.id, title};
    }

    function childNames(name) {
        return children.get(name) || [];
    }

    function rebuildChildren() {
        children = new Map();
        for (const [child, parents] of draft) {
            for (const parent of new Set(parents)) {
                if (!children.has(parent)) children.set(parent, []);
                children.get(parent).push(child);
            }
        }
        for (const list of children.values()) list.sort();
    }

    function reachable(start, next) {
        const seen = new Set(start);
        const pending = [...seen];
        while (pending.length) {
            const name = pending.pop();
            for (const child of next(name)) {
                if (seen.has(child)) continue;
                seen.add(child);
                pending.push(child);
            }
        }
        return seen;
    }

    function hiddenNames() {
        if (!collapsed.size) return new Set();
        const candidates = [];
        const forwardChildren = name => childNames(name).filter(child => hosts.get(child).level > hosts.get(name).level);
        for (const name of collapsed) candidates.push(...forwardChildren(name));
        const descendants = reachable(candidates, forwardChildren);
        const seeds = graph.nodes.filter(node => !descendants.has(node.id)).map(node => node.id);
        const visible = reachable(seeds, name => collapsed.has(name) ? [] : childNames(name));
        for (const name of visible) descendants.delete(name);
        return descendants;
    }

    function countProblems(names) {
        let down = 0;
        let unreachable = 0;
        for (const name of names) {
            const status = hostStatus(name);
            if (status === 'DOWN') down++;
            if (status === 'UNREACHABLE') unreachable++;
        }
        return {down, unreachable};
    }

    function updateBranchStatus() {
        branchStatus = new Map();
        for (const name of collapsed) {
            if (hidden.has(name)) continue;
            const direct = childNames(name).filter(child => hidden.has(child));
            if (!direct.length) continue;
            const folded = reachable(direct, child => childNames(child).filter(candidate => hidden.has(candidate)));
            branchStatus.set(name, {direct: direct.length, total: folded.size, ...countProblems(folded)});
        }
        const overview = control('overview');
        overview.textContent = `Showing ${graph.nodes.length - hidden.size} of ${graph.nodes.length} hosts`;
        const hiddenStatus = control('hidden-status');
        hiddenStatus.hidden = !hidden.size;
        if (hidden.size) {
            const {down, unreachable} = countProblems(hidden);
            hiddenStatus.textContent = `${hidden.size} hidden · ${down} DOWN · ${unreachable} UNREACHABLE`;
            hiddenStatus.dataset.status = down ? 'DOWN' : unreachable ? 'UNREACHABLE' : '';
        }
    }

    function ancestorNames(name) {
        const found = [];
        const seen = new Set();
        const pending = [name];
        while (pending.length) {
            const current = pending.pop();
            for (const parent of draft.get(current) || []) {
                if (seen.has(parent)) continue;
                seen.add(parent);
                found.push(parent);
                pending.push(parent);
            }
        }
        return found;
    }

    function largeBranches() {
        return new Set([...hosts.keys()].filter(name => childNames(name).length > largeBranchLimit));
    }

    function defaultBranches() {
        if (graph.nodes.length <= smallGraphLimit) return new Set();
        if (graph.nodes.length > mediumGraphLimit) {
            const wide = largeBranches();
            if (wide.size) return wide;
            return new Set(graph.nodes.filter(node => node.level === 4 && childNames(node.id).length)
                .map(node => node.id));
        }
        const branches = new Set();
        for (const node of graph.nodes) {
            const direct = childNames(node.id);
            if (node.level <= 2 && direct.length > mediumBranchLimit) {
                for (const child of direct) {
                    if (reachable(childNames(child), childNames).size >= mediumSubtreeLimit) branches.add(child);
                }
            } else if (node.level > 2 && reachable(direct, childNames).size > mediumBranchLimit) branches.add(node.id);
        }
        return branches;
    }

    function positions(leftToRight = horizontal) {
        const visible = graph.nodes.filter(node => !hidden.has(node.id));
        const branches = new Map(visible.map(node => [node.id, []]));
        const roots = [];
        for (const node of visible) {
            const parents = (draft.get(node.id) || []).filter(name => branches.has(name)
                && hosts.get(name).level < node.level);
            parents.sort((a, b) => hosts.get(b).level - hosts.get(a).level || hosts.get(a).index - hosts.get(b).index);
            if (parents.length) branches.get(parents[0]).push(node.id);
            else roots.push(node.id);
        }
        const acrossGap = leftToRight ? (graph.nodes.length <= smallGraphLimit ? compactRowGap : rowGap) : columnGap;
        const columnCount = columns(leftToRight, acrossGap);
        const widths = new Map();
        const levelRows = new Map(visible.map(node => [node.level, 1]));
        const leafBundle = list => list.length && list.every(name => !branches.get(name).length)
            && list.every(name => hosts.get(name).level === hosts.get(list[0]).level);
        for (const node of [...visible].sort((a, b) => b.level - a.level)) {
            const list = branches.get(node.id);
            const bundled = leafBundle(list);
            widths.set(node.id, bundled ? Math.min(columnCount, list.length)
                : Math.max(1, list.reduce((sum, name) => sum + widths.get(name), 0)));
            if (bundled) {
                const level = hosts.get(list[0]).level;
                levelRows.set(level, Math.max(levelRows.get(level), Math.ceil(list.length / columnCount)));
            }
        }
        if (leafBundle(roots)) {
            const level = hosts.get(roots[0]).level;
            levelRows.set(level, Math.max(levelRows.get(level), Math.ceil(roots.length / columnCount)));
        }
        const depths = new Map();
        const depthGap = leftToRight ? columnGap : rowGap;
        let depth = 0;
        for (const level of [...levelRows.keys()].sort((a, b) => a - b)) {
            depths.set(level, depth);
            depth += levelRows.get(level) * depthGap + 56;
        }
        const placed = [];
        const pending = [{list: roots, center: 0}];
        while (pending.length) {
            const {list, center} = pending.pop();
            const bundled = leafBundle(list);
            const span = list.reduce((sum, name) => sum + widths.get(name), 0);
            let start = center - span / 2;
            list.forEach((name, index) => {
                const row = bundled ? Math.floor(index / columnCount) : 0;
                const rowCount = Math.min(columnCount, list.length - row * columnCount);
                const across = bundled ? center + index % columnCount - (rowCount - 1) / 2
                    : start + widths.get(name) / 2;
                const down = depths.get(hosts.get(name).level) + row * depthGap;
                placed.push({id: hosts.get(name).index,
                    x: leftToRight ? down : across * acrossGap, y: leftToRight ? across * acrossGap : down});
                if (branches.get(name).length) pending.push({list: branches.get(name), center: across});
                start += widths.get(name);
            });
        }
        return placed;
    }

    function sealChildren(name) {
        for (const child of childNames(name)) {
            if (childNames(child).length) collapsed.add(child);
        }
    }

    function openAncestors(name) {
        const ancestors = ancestorNames(name);
        const opened = ancestors.filter(parent => collapsed.delete(parent));
        if (graph.nodes.length <= mediumGraphLimit) return opened.length > 0;
        const path = new Set([name, ...ancestors]);
        for (const parent of opened) {
            for (const child of childNames(parent)) {
                if (path.has(child) || !childNames(child).length || collapsed.has(child)) continue;
                collapsed.add(child);
            }
        }
        return opened.length > 0;
    }

    function setDirection(leftToRight) {
        horizontal = leftToRight;
        control('direction').setAttribute('aria-pressed', String(horizontal));
    }

    function defaultDirection() {
        const fitScale = leftToRight => {
            const layout = positions(leftToRight);
            const xs = layout.map(node => node.x);
            const ys = layout.map(node => node.y);
            return Math.min(canvas.clientWidth / (Math.max(...xs) - Math.min(...xs) + columnGap),
                canvas.clientHeight / (Math.max(...ys) - Math.min(...ys) + rowGap));
        };
        return graph.nodes.length > 0 && fitScale(true) > fitScale(false) * 1.12;
    }

    function fitVisible() {
        if (!network) return;
        const visible = graph.nodes.filter(node => !hidden.has(node.id)).map(node => hosts.get(node.id).index);
        if (!visible.length) return;
        network.redraw();
        network.fit({nodes: visible, maxZoomLevel: 1.2, animation: false});
    }

    function focusReadable(name, pin) {
        const visible = graph.nodes.filter(node => !hidden.has(node.id));
        if (!visible.length || !network) return;
        if (!pin && visible.length <= 8) {
            fitVisible();
            return;
        }
        const first = visible.reduce((best, node) => node.level < best.level
            || (node.level === best.level && childNames(node.id).length > childNames(best.id).length) ? node : best);
        const target = name && hosts.has(name) && !hidden.has(name) ? name : first.id;
        network.focus(hosts.get(target).index, {
            scale: 1, animation: false,
            offset: pin ? {x: 0, y: 0} : {x: 0, y: -Math.round((canvas.clientHeight || 520) * 0.3)}
        });
    }

    function applyView(mode) {
        if (!network) return;
        network.setOptions({edges: {smooth: {forceDirection: horizontal ? 'horizontal' : 'vertical'}}});
        hidden = hiddenNames();
        if (hidden.has(selected)) selected = null;
        updateBranchStatus();
        const placed = new Map(positions().map(item => [item.id, item]));
        const colors = palette();
        nodeData.update(graph.nodes.map(node => {
            const id = hosts.get(node.id).index;
            const place = moved.get(node.id) || placed.get(id) || {x: 0, y: 0};
            return {id, hidden: hidden.has(node.id), x: place.x, y: place.y,
                ...nodeText(node), ...nodeAppearance(node.id, colors)};
        }));
        refreshEdges();
        if (mode === 'fit') fitVisible();
        else if (mode === 'focus') focusReadable(selected, false);
    }

    function refreshEdges() {
        const colors = palette();
        const updates = [];
        for (const [child, list] of draft) {
            const before = original.get(child);
            const names = new Set([...before, ...list]);
            for (const parent of names) {
                if (!hosts.has(parent)) continue;
                const removed = !list.includes(parent);
                const added = !before.includes(parent);
                if (hidden.has(child) || hidden.has(parent)) continue;
                const related = !focusMode || selected === null || selected === child || selected === parent;
                const from = hosts.get(parent).index;
                const to = hosts.get(child).index;
                updates.push({id: from + ':' + to, from, to, dashes: added || removed, width: related ? 3 : 1.4,
                    color: {color: colors[removed ? 'down' : added ? 'up' : related ? 'accent' : 'muted'], opacity: related ? 1 : 0.12, inherit: false}});
            }
        }
        const ids = new Set(updates.map(edge => edge.id));
        edgeData.remove(edgeData.getIds().filter(id => !ids.has(id)));
        edgeData.update(updates);
    }

    function setSnapshot(data) {
        snapshot = data;
        const label = data.last_success ? 'Last successful poll ' + data.last_success.replace('T', ' ') : 'No successful snapshot yet';
        control('snapshot').textContent = label + (data.stale && data.last_success ? ' · Stale or degraded' : '');
        if (!network) return;
        updateBranchStatus();
        const colors = palette();
        nodeData.update(graph.nodes.map(node => {
            const id = hosts.get(node.id).index;
            const position = hidden.has(node.id) ? null : network.getPositions([id])[id];
            return {id, hidden: hidden.has(node.id), ...(position || {}), ...nodeText(node), ...nodeAppearance(node.id, colors)};
        }));
        if (selected !== null) {
            control('host-status').textContent = hostStatus(selected);
            control('host-status').dataset.status = hostStatus(selected);
        }
        renderBranchSummary();
    }

    function mountGraph(data) {
        graph = data;
        hosts = new Map(data.nodes.map((node, index) => [node.id, {...node, index}]));
        original = new Map(data.nodes.map(node => [node.id, node.parents]));
        draft = new Map(original);
        rebuildChildren();
        changed = new Set();
        undo = [];
        redo = [];
        conflicted = false;
        snapshot = data.snapshot;
        collapsed = defaultBranches();
        hidden = hiddenNames();
        updateBranchStatus();
        if (network) network.destroy();
        setDirection(defaultDirection());
        const colors = palette();
        const placed = new Map(positions().map(item => [item.id, item]));
        nodeData = new vis.DataSet(data.nodes.map(node => {
            const id = hosts.get(node.id).index;
            const place = placed.get(id) || {x: 0, y: 0};
            return {
                id, ...nodeText(node),
                widthConstraint: {maximum: 176},
                hidden: hidden.has(node.id),
                ...place,
                ...nodeAppearance(node.id, colors)
            };
        }));
        edgeData = new vis.DataSet();
        refreshEdges();
        network = new vis.Network(canvas, {nodes: nodeData, edges: edgeData}, {
            physics: false, layout: {improvedLayout: false},
            interaction: {hover: true, multiselect: false, selectConnectedEdges: false},
            nodes: {shape: 'box', margin: {top: 6, bottom: 6, left: 10, right: 10},
                borderWidth: 2, borderWidthSelected: 4, scaling: {label: {drawThreshold: 1}}},
            edges: {arrows: 'to', smooth: {enabled: true, type: 'cubicBezier', roundness: 0.25,
                forceDirection: horizontal ? 'horizontal' : 'vertical'}}
        });
        network.on('dragEnd', event => {
            for (const id of event.nodes) moved.set(graph.nodes[id].id, network.getPosition(id));
        });
        network.on('selectNode', event => select(graph.nodes[event.nodes[0]].id, false));
        network.on('deselectNode', () => select(null, false));
        fitVisible();
        setSnapshot(data.snapshot);
        if (edit) edit.disabled = !data.can_edit || !data.nodes.length;
        message(data.warnings.join(' ') || (hidden.size
            ? 'Some branches start collapsed. Select a branch to inspect its hidden hosts.'
            : (data.nodes.length ? 'Drag nodes to arrange this view. Arrows point from parent to child.' : 'No hosts are defined in localhost.cfg.')));
        if (!hosts.has(selected)) selected = null;
        select(selected, false);
        const search = control('search');
        search.dispatchEvent(new Event('input'));
    }

    function button(label, action, aria) {
        const element = document.createElement('button');
        element.type = 'button';
        element.textContent = label;
        if (aria) element.setAttribute('aria-label', aria);
        element.addEventListener('click', action);
        return element;
    }

    function relation(list, name, remove) {
        const item = document.createElement('li');
        if (hosts.has(name)) item.append(button(name, () => select(name, true)));
        else {
            const label = document.createElement('span');
            label.textContent = name + ' (outside this file)';
            item.append(label);
        }
        if (remove) item.append(button('Remove', remove, 'Remove parent ' + name));
        list.append(item);
    }

    function renderBranchSummary() {
        const summary = control('branch-summary');
        const branch = branchStatus.get(selected);
        summary.hidden = !branch;
        summary.textContent = branch ? branchDescription(branch) : '';
        summary.dataset.status = branch?.down ? 'DOWN' : branch?.unreachable ? 'UNREACHABLE' : '';
    }

    function renderDetails() {
        const node = hosts.get(selected);
        const status = control('host-status');
        const childList = node ? [...(children.get(node.id) || [])].sort() : [];
        const query = control('child-query').value.trim().toLowerCase();
        control('host').textContent = node ? node.id : 'Host details';
        control('address').textContent = node ? [node.label !== node.id ? node.label : '', node.address].filter(Boolean).join(' · ') : '';
        status.textContent = node ? hostStatus(node.id) : 'Select a node or find a host.';
        status.dataset.status = node ? hostStatus(node.id) : '';
        control('parent-count').textContent = node ? '(' + draft.get(node.id).length + ')' : '';
        control('child-count').textContent = node ? '(' + childList.length + ')' : '';
        const branch = control('branch');
        branch.hidden = !node || !childList.length;
        const folded = branchStatus.get(selected);
        branch.textContent = node && collapsed.has(node.id)
            ? (folded ? `Show ${folded.direct} ${folded.direct === 1 ? 'child' : 'children'}` : 'Expand branch')
            : 'Hide children';
        renderBranchSummary();
        control('child-filter').hidden = childList.length <= 8;
        control('parents').replaceChildren();
        control('children').replaceChildren();
        const candidate = control('candidate');
        candidate.replaceChildren();
        if (node) {
            for (const name of draft.get(node.id)) {
                relation(control('parents'), name, editing && !saving ? () => {
                    change(node.id, draft.get(node.id).filter(value => value !== name));
                } : null);
            }
            for (const name of childList) {
                if (!query || name.toLowerCase().includes(query)) relation(control('children'), name);
            }
            if (editing) {
                const skip = new Set([node.id, ...draft.get(node.id)]);
                for (const name of hosts.keys()) {
                    if (!skip.has(name)) candidate.add(new Option(name, name));
                }
            }
        }
        candidate.disabled = saving || !candidate.length;
        control('add').disabled = candidate.disabled;
        control('undo').disabled = saving || !undo.length;
        control('redo').disabled = saving || !redo.length;
        control('cancel').disabled = saving;
        control('update').disabled = saving || conflicted || !changed.size;
        control('draft').textContent = conflicted ? 'Cancel this draft to load the current topology before retrying.' :
            changed.size ? changed.size + ' host(s) changed · dashed green adds, dashed red removals' : 'No pending changes';
    }

    function select(name, center) {
        if (name !== null && !hosts.has(name)) name = null;
        let revealed = false;
        if (center && hidden.has(name)) revealed = openAncestors(name);
        selected = name;
        if (revealed) applyView('hold');
        else if (network) {
            const colors = palette();
            nodeData.update(graph.nodes.map(node => ({id: hosts.get(node.id).index, ...nodeAppearance(node.id, colors)})));
            refreshEdges();
        }
        if (name !== null && network) {
            const id = hosts.get(name).index;
            network.selectNodes([id], false);
            if (center) focusReadable(name, true);
        } else if (network) network.unselectAll();
        renderDetails();
        if (center && name) message('Focused ' + name + '.');
    }

    function applyDraft(name, list) {
        draft.set(name, list);
        const before = original.get(name);
        if (before.length === list.length && before.every(parent => list.includes(parent))) changed.delete(name);
        else changed.add(name);
        rebuildChildren();
        applyView('hold');
        renderDetails();
    }

    function change(name, list) {
        if (!editing || saving) return;
        undo.push({name, before: draft.get(name), after: list});
        redo = [];
        applyDraft(name, list);
    }

    function setEditing(value) {
        editing = value;
        control('editor').hidden = !value;
        edit.disabled = value || !graph.can_edit;
        renderDetails();
    }

    async function load() {
        const requestGeneration = ++generation;
        const data = await json(root.dataset.graph);
        if (requestGeneration === generation) mountGraph(data);
    }

    control('search').addEventListener('input', event => {
        const query = event.target.value.trim().toLowerCase();
        const result = control('results');
        result.replaceChildren();
        result.hidden = !query;
        if (!query) return;
        const matches = [...hosts.values()].filter(node => [node.id, node.label, node.address]
            .some(value => value.toLowerCase().includes(query)));
        for (const node of matches.slice(0, 8)) result.append(button(node.id, () => select(node.id, true)));
        if (!matches.length) result.textContent = 'No matching hosts.';
        else if (matches.length > 8) {
            const more = document.createElement('span');
            more.textContent = 'Showing 8 of ' + matches.length;
            result.append(more);
        }
    });

    for (const [action, multiplier] of [['in', 1.25], ['out', 0.8]]) {
        control(action).onclick = () => {
            if (!network) return;
            const scale = network.getScale();
            network.moveTo({scale: Math.max(Math.min(0.05, scale), Math.min(2.4, scale * multiplier))});
        };
    }
    control('fit').onclick = fitVisible;
    control('reset').onclick = () => {
        if (!network) return;
        moved.clear();
        applyView('fit');
    };
    control('default-view').onclick = () => {
        if (!network) return;
        collapsed = defaultBranches();
        hidden = hiddenNames();
        setDirection(defaultDirection());
        moved.clear();
        applyView('fit');
        select(selected, false);
        message('Default view restored.');
    };
    control('focus').onclick = event => {
        focusMode = !focusMode;
        event.currentTarget.setAttribute('aria-pressed', String(focusMode));
        if (network) select(selected, false);
    };
    control('collapse').onclick = () => {
        if (!network) return;
        collapsed = largeBranches();
        applyView('fit');
        message(collapsed.size
            ? 'Large branches are collapsed. Select a host to show its children.'
            : `No branch has more than ${largeBranchLimit} children.`);
        select(selected, false);
    };
    control('show-all').onclick = () => {
        if (!network) return;
        collapsed = new Set();
        applyView('fit');
        message('Every host is visible. Zoom in or find a host to read smaller labels.');
        if (selected) select(selected, false);
    };
    control('branch').onclick = () => {
        if (!selected) return;
        if (collapsed.has(selected)) {
            collapsed.delete(selected);
            if (graph.nodes.length > mediumGraphLimit) sealChildren(selected);
            message('Branch expanded.');
        } else {
            collapsed.add(selected);
            message('Branch collapsed.');
        }
        applyView(graph.nodes.length > mediumGraphLimit ? 'focus' : 'fit');
        select(selected, false);
    };
    control('child-query').addEventListener('input', () => renderDetails());
    control('direction').onclick = () => {
        setDirection(!horizontal);
        control('reset').click();
    };
    const map = canvas.closest('.topology-map');
    if (!map.requestFullscreen || !document.fullscreenEnabled) control('expand').hidden = true;
    control('expand').onclick = async () => {
        try {
            if (document.fullscreenElement === map) await document.exitFullscreen();
            else await map.requestFullscreen();
        } catch {
            message('Fullscreen is unavailable.');
        }
    };
    document.addEventListener('fullscreenchange', () => {
        const expanded = document.fullscreenElement === map;
        control('expand').textContent = expanded ? 'Exit full screen' : 'Full screen';
        control('expand').setAttribute('aria-pressed', String(expanded));
        requestAnimationFrame(fitVisible);
    });

    if (edit) edit.onclick = () => setEditing(true);
    control('add').onclick = () => {
        const parent = control('candidate').value;
        if (selected !== null && parent) change(selected, [...draft.get(selected), parent]);
    };
    control('undo').onclick = () => {
        const entry = undo.pop();
        if (entry) { redo.push(entry); applyDraft(entry.name, entry.before); }
    };
    control('redo').onclick = () => {
        const entry = redo.pop();
        if (entry) { undo.push(entry); applyDraft(entry.name, entry.after); }
    };
    control('cancel').onclick = async () => {
        draft = new Map(original);
        changed = new Set();
        undo = [];
        redo = [];
        rebuildChildren();
        applyView('hold');
        setEditing(false);
        if (conflicted) {
            try { await load(); }
            catch (error) { message(error.message); edit.disabled = true; }
        }
    };
    control('update').onclick = () => {
        const summary = control('summary');
        summary.replaceChildren();
        for (const name of changed) {
            const item = document.createElement('li');
            item.textContent = name + ' · ' + (original.get(name).join(', ') || 'No parents') +
                ' → ' + (draft.get(name).join(', ') || 'No parents');
            summary.append(item);
        }
        dialog.showModal();
    };
    control('back').onclick = () => dialog.close();
    dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
    control('submit').onclick = async () => {
        if (saving || conflicted) return;
        saving = true;
        control('submit').disabled = true;
        control('back').disabled = true;
        renderDetails();
        let committed = false;
        try {
            const changes = Object.fromEntries([...changed].map(name => [name, draft.get(name)]));
            const result = await json(root.dataset.save, {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content},
                body: JSON.stringify({revision: graph.revision, changes})
            });
            if (result?.success !== true || typeof result.changed !== 'boolean') {
                throw new Error('The dashboard did not confirm the update. Reload the topology before retrying.');
            }
            committed = true;
            dialog.close();
            setEditing(false);
            await load();
            message('Topology updated.');
        } catch (error) {
            if (!committed && (error.status === 409 || !error.status)) conflicted = true;
            dialog.close();
            if (committed) edit.disabled = true;
            message(committed ? 'Changes applied. Reload the page to see the current topology.' : error.message);
        } finally {
            saving = false;
            control('submit').disabled = false;
            control('back').disabled = false;
            renderDetails();
        }
    };

    async function poll() {
        const requestGeneration = generation;
        try {
            if (network && !document.hidden && !saving) {
                const data = await json(root.dataset.status);
                if (requestGeneration === generation) setSnapshot(data);
            }
        } catch {
            control('snapshot').textContent = 'Status refresh failed · showing last received values';
        } finally {
            setTimeout(poll, 30000);
        }
    }
    new MutationObserver(() => {
        if (network) { setSnapshot(snapshot); refreshEdges(); }
    }).observe(document.documentElement, {attributeFilter: ['data-theme']});
    load().catch(error => {
        message(error.message);
        control('snapshot').textContent = 'Topology unavailable. Reload the page to try again.';
    });
    setTimeout(poll, 30000);
})();
