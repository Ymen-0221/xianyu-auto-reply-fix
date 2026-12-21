// Bind to one dialog only. No recipient values in the order list, browser storage or toasts.
(() => {
    'use strict';
    window.mountOrderShipping = (modal, id) => {
        const panel = modal.querySelector('[data-order-shipping]');
        const endpoint = '/api/orders/' + encodeURIComponent(id);
        const controller = new AbortController();
        let revision = '', busy = false;
        const labels = {name: '收货人', phone: '联系电话', address: '收货地址'};
        const titles = {pre_ship: '发货前收货信息', latest: '最近获取', first: '首次获取', manual: '手动补录'};
        function element(tag, parent, text, style = '') {
            const node = document.createElement(tag);
            node.className = style;
            node.textContent = text;
            parent.append(node);
            return node;
        }
        const header = element('div', panel, '', 'd-flex flex-wrap align-items-center gap-2 mb-2');
        element('h6', header, '收货信息', 'mb-0 me-auto');
        const actions = element('div', header, '', 'd-flex flex-wrap gap-2');
        const status = element('div', panel, '', 'small text-muted');
        status.setAttribute('role', 'status');
        const body = element('div', panel, '');
        const active = () => !controller.signal.aborted && panel.isConnected;

        function button(parent, text, run, color = 'outline-secondary') {
            const btn = element('button', parent, text, 'btn btn-sm btn-' + color);
            btn.type = 'button';
            btn.onclick = () => { if (!busy) run(); };
            return btn;
        }
        async function request(path, method = 'GET', data) {
            const headers = {Authorization: 'Bearer ' + getAuthToken()};
            if (data) headers['Content-Type'] = 'application/json';
            const res = await fetch(endpoint + path, {method, headers, signal: controller.signal,
                cache: 'no-store', body: data ? JSON.stringify(data) : undefined});
            const info = await res.json().catch(() => null);
            if (!res.ok || !info || info.success === false) {
                const error = new Error(res.status === 401 ? '登录已失效，请重新登录' :
                    res.status === 403 || res.status === 404 ? '无权访问此订单或订单已删除' :
                    (typeof info?.detail === 'string' ? info.detail : info?.message || '操作失败，请稍后再试'));
                error.reset = [401, 403, 404, 409].includes(res.status);
                throw error;
            }
            return info;
        }
        function clear() {
            body.replaceChildren();
            actions.replaceChildren();
            status.textContent = '';
        }
        async function run(task, message = '正在读取收货信息…') {
            if (busy || !active()) return;
            busy = true;
            status.className = 'small text-muted mb-1';
            status.textContent = message;
            const controls = [...panel.querySelectorAll('button,input,textarea')];
            controls.forEach(node => node.disabled = true);
            try {
                await task();
            } catch (err) {
                if (!active()) return;
                if (err.reset) clear();
                status.className = 'small text-danger mb-1';
                status.textContent = err instanceof TypeError ? '连接失败，请稍后重试' : err.message;
                if (!body.childElementCount && !actions.childElementCount) {
                    button(actions, '重新读取', () => load());
                }
            } finally {
                controls.forEach(node => node.disabled = false);
                busy = false;
            }
        }
        function load(reveal = false, editing = false) {
            if (!reveal) clear();
            return run(async () => {
                const state = await request('/shipping' + (reveal ? '?reveal=true' : ''));
                if (!active()) return;
                if (editing) edit(state);
                else render(state);
            });
        }
        function change(action, fields) {
            return run(async () => {
                const state = await request('/shipping', 'PUT', {action, revision, fields});
                if (!active()) return;
                render(state);
                status.textContent = action === 'save' ? '已保存到本订单，未修改闲鱼平台信息。' : '已清除所选记录。';
            }, '正在保存…');
        }
        function refresh() {
            clear();
            return run(async () => {
                const info = await request('/refresh', 'POST');
                if (!active()) return;
                if (info.updated) {
                    const badge = modal.querySelector('[data-order-status]');
                    if (badge) {
                        badge.textContent = getOrderStatusText(info.new_status);
                        badge.className = 'badge ' + getOrderStatusClass(info.new_status);
                    }
                }
                refreshOrdersData();
                const state = await request('/shipping');
                if (!active()) return;
                const changed = state.revision !== revision;
                render(state);
                status.textContent = changed ? '已刷新，请核对最新收货信息。' : '订单已刷新，未获取到新的收货信息。';
            }, '正在刷新平台订单详情，请稍候…');
        }
        function render(state) {
            clear();
            revision = state.revision;
            const {records, revealed} = state;
            const present = Object.keys(records).length > 0;
            if (present) button(actions, revealed ? '隐藏' : '查看收货信息', () => load(!revealed), 'outline-primary');
            button(actions, '刷新订单', refresh);
            button(actions, records.manual ? '编辑补录' : '手动补录', () => load(!!records.manual, true), 'outline-primary');
            if (state.closed && !records.pre_ship) {
                element('p', body, '没有留存发货前的收货信息。发货后刷新只能获取当前可见信息，无法还原发货前地址。',
                    'small text-muted mb-2');
            } else if (!records.latest) {
                element('p', body, '暂无平台收货信息。可刷新订单，或在「历史同步」中勾选「同步订单详情」补取。无需物流的订单可能没有地址。',
                    'small text-muted mb-2');
            }
            for (const source of ['pre_ship', 'latest', 'first', 'manual']) {
                if (source === 'latest' && state.pre_ship_is_latest) continue;
                const row = records[source];
                if (!row) continue;
                const before = source === 'pre_ship';
                const card = element('div', body, '', 'border rounded p-2 mb-2' + (before ? ' border-primary' : ''));
                const bar = element('div', card, '', 'd-flex align-items-center gap-2 flex-wrap mb-1');
                element('strong', bar, titles[source], 'small');
                if (before) element('span', bar, state.closed ? '已锁定' : '发货前可更新',
                    'badge ' + (state.closed ? 'text-bg-success' : 'text-bg-secondary'));
                element('span', bar, new Date(row.at).toLocaleString('zh-CN', {hour12:false}), 'small text-muted');
                if (before && state.pre_ship_is_latest) element('span', bar, '最近获取', 'small text-muted');
                if (row.masked) element('span', bar, '含掩码', 'badge text-bg-secondary');
                if (before) {
                    element('p', card, state.closed ? '以上为获取时间。后续刷新、补发或手动补录不会覆盖这份记录。' :
                        '按平台返回的发货前信息更新，首次发货成功后锁定。', 'small text-muted mb-1');
                }
                if (source === 'manual') {
                    button(bar, '删除补录', () => {
                        if (confirm('删除本订单的手动补录？平台同步记录会保留。')) change('remove_manual');
                    }, 'outline-danger').classList.add('ms-auto');
                }
                for (const [key, label] of Object.entries(labels)) {
                    const line = element('div', card, '', 'd-flex gap-2 small mt-1');
                    element('span', line, label, 'text-muted text-nowrap flex-shrink-0').style.width = '4.5em';
                    element('span', line, row.fields[key] || '未提供', 'text-break');
                }
            }
            if (present) {
                const foot = element('div', body, '', 'd-flex align-items-center gap-2');
                element('small', foot, '平台记录以获取时可见内容为准。发货前请在闲鱼核对最新地址。', 'text-muted me-auto');
                button(foot, '清除记录', () => {
                    const warning = state.closed && records.pre_ship ?
                        '清除本订单的全部收货信息？发货前记录将永久删除，刷新也无法恢复。' :
                        '清除本订单在本站保存的全部收货信息？下次同步时可能重新获取，闲鱼订单不受影响。';
                    if (confirm(warning)) change('clear');
                }, 'outline-danger').classList.add('text-nowrap');
            }
        }
        function edit(state) {
            clear();
            revision = state.revision;
            const fields = state.records.manual?.fields || {};
            element('p', body, '仅保存到本站，平台同步记录会单独保留。', 'small text-muted mb-2');
            const inputs = {};
            for (const [key, label] of Object.entries(labels)) {
                const group = element('label', body, '', 'd-block small mb-2');
                element('span', group, label, 'd-block mb-1');
                const input = element(key === 'address' ? 'textarea' : 'input', group, '', 'form-control form-control-sm');
                input.autocomplete = 'off';
                input.maxLength = {name:64, phone:36, address:320}[key];
                input.value = fields[key] || '';
                if (key === 'phone') input.type = 'tel';
                inputs[key] = input;
            }
            const row = element('div', body, '', 'd-flex justify-content-end gap-2');
            button(row, '取消', () => load());
            button(row, '保存补录', () => {
                const values = Object.fromEntries(Object.entries(inputs).map(([k, input]) => [k, input.value.trim()]));
                change('save', values);
            }, 'primary');
            inputs.name.focus();
        }
        modal.addEventListener('hide.bs.modal', () => {
            controller.abort();
            clear();
        }, {once:true});
        load();
    };
})();
